from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.views.decorators.http import require_http_methods
from django.db import transaction
from django.db.models import Q, Count, Exists, OuterRef
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.http import HttpResponse, FileResponse, Http404
from django.urls import reverse
from datetime import datetime, time
import json
import mimetypes
import os

from django.utils.safestring import mark_safe
from core.navigation import safe_next_url, with_next
from .models import (
    Assignment,
    AssignmentSubmission,
    AssignmentSubmissionFile,
    AssignmentCollaborator,
    AssignmentComment,
)
from .forms import (
    AssignmentForm,
    SubmissionForm,
    FeedbackForm,
    CollaboratorForm,
    CommentForm,
    TeacherMarkSubmissionForm,
)
from courses.models import Course, Enrollment
from courses.utils import can_view_course_as_teacher
from units.models import Unit, Tema
from accounts.models import UserActivityLog
from accounts.activity import log_user_activity
from django.contrib.auth import get_user_model


User = get_user_model()


def _guide_materials_for_request_user(user, assignment):
    """Materiales guía de la tarea visibles para el usuario (docente: todos; alumno: publicados y no privados)."""
    from materials.models import Material

    qs = Material.objects.filter(assignment=assignment).order_by('-uploaded_at')
    if user.can_view_as_teacher():
        return qs
    return qs.filter(is_published=True).filter(
        Q(visibility='public') | Q(visibility='enrolled')
    )


def _resolve_submission_file_field(submission, attachment_id=None):
    """
    Devuelve (django FileField file, nombre para descarga) o (None, None).
    """
    if attachment_id is not None:
        att = get_object_or_404(
            AssignmentSubmissionFile,
            pk=attachment_id,
            submission_id=submission.pk,
        )
        ff = att.file
        name = att.original_filename or os.path.basename(ff.name)
        return ff, name
    att = submission.attachment_files.order_by('order', 'id').first()
    if att:
        ff = att.file
        name = att.original_filename or os.path.basename(ff.name)
        return ff, name
    if submission.file:
        ff = submission.file
        name = submission.original_filename or os.path.basename(ff.name)
        return ff, name
    return None, None


def _content_type_for(filename):
    content_type, _ = mimetypes.guess_type(filename)
    if content_type:
        return content_type
    ext = os.path.splitext(filename)[1].lower()
    content_type_map = {
        '.pdf': 'application/pdf',
        '.doc': 'application/msword',
        '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        '.ppt': 'application/vnd.ms-powerpoint',
        '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
        '.xls': 'application/vnd.ms-excel',
        '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
    }
    return content_type_map.get(ext, 'application/octet-stream')


def _http_response_from_uploaded_file(field_file, filename, *, inline):
    """Entrega el archivo por streaming desde el almacenamiento (local o s3fs).

    Antes hacia field_file.read() completo en memoria: hasta 50 MB por descarga
    (el limite de subida), leidos desde el bucket montado por s3fs, antes de mandar
    el primer byte. Unas pocas descargas concurrentes de archivos grandes se comian
    la RAM del contenedor. FileResponse lee en bloques y arma el Content-Disposition.
    """
    return FileResponse(
        field_file.open('rb'),
        content_type=_content_type_for(filename),
        as_attachment=not inline,
        filename=filename,
    )


@login_required
def teacher_submission_report(request):
    """Reporte docente de entregas por alumno con filtros por curso, unidad, alumno y fechas."""
    if not request.user.can_view_as_teacher():
        messages.error(request, 'Esta vista es solo para docentes.')
        return redirect('dashboard')

    managed_courses = Course.objects.filter(
        Q(instructor=request.user) | Q(collaborators=request.user)
    ).distinct().order_by('title')

    course_id_raw = request.GET.get('course', '').strip()
    unit_id_raw = request.GET.get('unit', '').strip()
    student_id_raw = request.GET.get('student', '').strip()
    selected_course_id = None
    selected_unit_id = None
    selected_student_id = None

    courses_for_report = managed_courses
    if course_id_raw:
        try:
            cid = int(course_id_raw)
        except ValueError:
            cid = None
        if cid is not None:
            if managed_courses.filter(pk=cid).exists():
                selected_course_id = cid
                courses_for_report = managed_courses.filter(pk=cid)
            else:
                messages.warning(request, 'El curso seleccionado no está disponible o no lo gestionás.')

    assignments_qs = Assignment.objects.filter(course__in=courses_for_report)

    # Unidades por curso (JSON para rellenar el select sin recargar al elegir curso)
    units_by_course = {}
    for row in Unit.objects.filter(course__in=managed_courses).order_by(
        'course_id', 'order', 'pk'
    ).values('id', 'title', 'course_id'):
        key = str(row['course_id'])
        units_by_course.setdefault(key, []).append(
            {'id': row['id'], 'title': row['title']}
        )
    units_by_course_json = mark_safe(json.dumps(units_by_course, ensure_ascii=False))

    if unit_id_raw:
        try:
            uid = int(unit_id_raw)
        except ValueError:
            uid = None
        if uid is not None:
            unit_obj = Unit.objects.filter(pk=uid, course__in=managed_courses).select_related('course').first()
            if not unit_obj:
                messages.warning(request, 'La unidad seleccionada no existe o no pertenece a tus cursos.')
            elif not selected_course_id:
                messages.warning(request, 'Seleccioná un curso para poder filtrar por unidad.')
            elif unit_obj.course_id != selected_course_id:
                messages.warning(request, 'La unidad no pertenece al curso seleccionado.')
            else:
                selected_unit_id = uid
                assignments_qs = assignments_qs.filter(tema__unit_id=uid)

    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()

    if start_date:
        try:
            start_parsed = datetime.strptime(start_date, '%Y-%m-%d')
            start_dt = timezone.make_aware(
                datetime.combine(start_parsed.date(), time.min),
                timezone.get_current_timezone(),
            )
            assignments_qs = assignments_qs.filter(due_date__gte=start_dt)
        except ValueError:
            messages.warning(request, 'La fecha desde no tiene un formato válido.')

    if end_date:
        try:
            end_parsed = datetime.strptime(end_date, '%Y-%m-%d')
            end_dt = timezone.make_aware(
                datetime.combine(end_parsed.date(), time.max),
                timezone.get_current_timezone(),
            )
            assignments_qs = assignments_qs.filter(due_date__lte=end_dt)
        except ValueError:
            messages.warning(request, 'La fecha hasta no tiene un formato válido.')

    assignments_qs = assignments_qs.select_related('course', 'tema', 'tema__unit')
    assignment_ids = list(assignments_qs.values_list('id', flat=True))

    totals_by_course = {
        row['course_id']: row['total']
        for row in assignments_qs.values('course_id').annotate(total=Count('id'))
    }

    enrollments_base = Enrollment.objects.filter(
        course__in=courses_for_report,
        status='approved',
    )

    # Alumnos inscriptos en los cursos del filtro (para el desplegable "Alumno")
    student_ids_in_scope = enrollments_base.values_list('student_id', flat=True).distinct()
    students_for_select = User.objects.filter(
        pk__in=student_ids_in_scope,
        user_type='student',
    ).order_by('last_name', 'first_name', 'username')

    if student_id_raw:
        try:
            sid = int(student_id_raw)
        except ValueError:
            sid = None
        if sid is not None:
            if enrollments_base.filter(student_id=sid).exists():
                selected_student_id = sid
            else:
                messages.warning(request, 'El alumno seleccionado no pertenece al curso o no está inscripto.')

    enrollments = enrollments_base.select_related('student', 'course').order_by(
        'course__title', 'student__last_name', 'student__first_name'
    )
    if selected_student_id is not None:
        enrollments = enrollments.filter(student_id=selected_student_id)

    submitted_by_pair = {
        (row['assignment__course_id'], row['student_id']): row['submitted']
        for row in AssignmentSubmission.objects.filter(
            assignment_id__in=assignment_ids
        ).values('assignment__course_id', 'student_id').annotate(
            submitted=Count('assignment_id', distinct=True)
        )
    } if assignment_ids else {}

    rows = []
    for enrollment in enrollments:
        total_assignments = totals_by_course.get(enrollment.course_id, 0)
        submitted_count = submitted_by_pair.get((enrollment.course_id, enrollment.student_id), 0)
        percentage = round((submitted_count / total_assignments) * 100, 2) if total_assignments else 0
        rows.append({
            'course': enrollment.course,
            'student': enrollment.student,
            'total_assignments': total_assignments,
            'submitted_count': submitted_count,
            'percentage': percentage,
        })

    context = {
        'rows': rows,
        'start_date': start_date,
        'end_date': end_date,
        'managed_courses': managed_courses,
        'units_by_course_json': units_by_course_json,
        'students_for_select': students_for_select,
        'selected_course_id': selected_course_id,
        'selected_unit_id': selected_unit_id,
        'selected_student_id': selected_student_id,
    }
    return render(request, 'assignments/teacher_submission_report.html', context)


@login_required
def student_deliveries(request, course_id, student_id):
    """Teacher overview of one student's assignments and delivery status in a course."""
    course = get_object_or_404(Course, id=course_id)
    if not can_view_course_as_teacher(request.user, course):
        messages.error(request, 'No tenés permiso para ver las entregas de este curso.')
        return redirect('course_detail', course_id=course_id)

    student = get_object_or_404(User, id=student_id, user_type='student')
    enrollment = Enrollment.objects.filter(
        course=course,
        student=student,
        status='approved',
    ).first()
    if not enrollment:
        messages.error(request, 'El alumno no está inscripto en este curso.')
        return redirect('course_detail', course_id=course_id)

    unit_id_raw = request.GET.get('unit', '').strip()
    tema_id_raw = request.GET.get('tema', '').strip()
    selected_unit_id = None
    selected_tema_id = None

    units = Unit.objects.filter(course=course).order_by('order', 'pk')
    temas_by_unit = {}
    for row in Tema.objects.filter(unit__course=course).order_by(
        'unit_id', 'order', 'pk'
    ).values('id', 'title', 'unit_id'):
        key = str(row['unit_id'])
        temas_by_unit.setdefault(key, []).append(
            {'id': row['id'], 'title': row['title']}
        )
    temas_by_unit_json = mark_safe(json.dumps(temas_by_unit, ensure_ascii=False))

    assignments_qs = Assignment.objects.filter(course=course).annotate(
        target_count=Count('target_students')
    ).filter(
        Q(target_count=0) | Q(target_students=student)
    ).distinct().select_related('tema', 'tema__unit')

    if unit_id_raw:
        try:
            uid = int(unit_id_raw)
        except ValueError:
            uid = None
        if uid is not None:
            if units.filter(pk=uid).exists():
                selected_unit_id = uid
                assignments_qs = assignments_qs.filter(tema__unit_id=uid)
            else:
                messages.warning(request, 'La unidad seleccionada no pertenece a este curso.')

    if tema_id_raw:
        try:
            tid = int(tema_id_raw)
        except ValueError:
            tid = None
        if tid is not None:
            tema_obj = Tema.objects.filter(pk=tid, unit__course=course).select_related('unit').first()
            if not tema_obj:
                messages.warning(request, 'El tema seleccionado no pertenece a este curso.')
            elif selected_unit_id and tema_obj.unit_id != selected_unit_id:
                messages.warning(request, 'El tema no pertenece a la unidad seleccionada.')
            else:
                selected_tema_id = tid
                if not selected_unit_id:
                    selected_unit_id = tema_obj.unit_id
                assignments_qs = assignments_qs.filter(tema_id=tid)

    assignments_qs = assignments_qs.order_by(
        'tema__unit__order',
        'tema__unit_id',
        'tema__order',
        'tema_id',
        'due_date',
        'created_at',
    )
    assignments = list(assignments_qs)
    assignment_ids = [a.id for a in assignments]

    latest_by_assignment = {}
    if assignment_ids:
        from .services import get_effective_submission
        for assignment in assignments:
            submission, is_collaborator = get_effective_submission(assignment, student)
            if submission is not None:
                latest_by_assignment[assignment.id] = {
                    'submission': submission,
                    'is_collaborator': is_collaborator,
                }

    now = timezone.now()
    rows = []
    submitted_count = 0
    pending_count = 0
    on_time_count = 0
    feedback_count = 0

    for assignment in assignments:
        entry = latest_by_assignment.get(assignment.id)
        latest_submission = entry['submission'] if entry else None
        is_collaborator = entry['is_collaborator'] if entry else False
        has_submitted = latest_submission is not None

        is_late = False
        has_feedback = False
        needs_resubmission = False
        due_passed = assignment.due_date is not None and now > assignment.due_date

        if has_submitted:
            submitted_count += 1
            is_late = latest_submission.is_late()
            if not is_late:
                on_time_count += 1
            has_feedback = (
                latest_submission.feedback_given_at is not None
                or bool(latest_submission.feedback and latest_submission.feedback.strip())
            )
            if has_feedback:
                feedback_count += 1
            needs_resubmission = bool(latest_submission.needs_resubmission)
        else:
            pending_count += 1

        unit = assignment.tema.unit if assignment.tema_id else None
        rows.append({
            'assignment': assignment,
            'unit': unit,
            'tema': assignment.tema,
            'has_submitted': has_submitted,
            'latest_submission': latest_submission,
            'is_collaborator': is_collaborator,
            'is_late': is_late,
            'has_feedback': has_feedback,
            'needs_resubmission': needs_resubmission,
            'due_passed': due_passed,
        })

    context = {
        'course': course,
        'student': student,
        'units': units,
        'temas_by_unit_json': temas_by_unit_json,
        'selected_unit_id': selected_unit_id,
        'selected_tema_id': selected_tema_id,
        'rows': rows,
        'total_assignments': len(rows),
        'submitted_count': submitted_count,
        'pending_count': pending_count,
        'on_time_count': on_time_count,
        'feedback_count': feedback_count,
    }
    return render(request, 'assignments/student_deliveries.html', context)


@login_required
def assignment_list(request, course_id, unit_id, tema_id):
    """List all assignments for a theme"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    
    # Check if user can view the theme
    can_view = False
    viewer_is_teacher = can_view_course_as_teacher(request.user, course)
    if viewer_is_teacher:
        can_view = True
    elif request.user.is_student():
        enrollment = Enrollment.objects.filter(
            student=request.user,
            course=course,
            status='approved'
        ).first()
        can_view = enrollment is not None and tema.is_visible_to_students()

    if not can_view:
        messages.error(request, 'No tienes permiso para ver las tareas de este tema.')
        return redirect('units:tema_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id)

    # Get assignments - teachers/observers see all, students only active and published
    if viewer_is_teacher:
        assignments = Assignment.objects.filter(tema=tema).order_by('due_date', 'created_at')
    else:
        from django.db.models import Q, Count
        assignments = Assignment.objects.filter(
            tema=tema,
            is_active=True,
            is_published=True,
        ).annotate(
            target_count=Count('target_students')
        ).filter(
            Q(target_count=0) | Q(target_students=request.user)
        ).distinct().order_by('due_date', 'created_at')
    
    # For each assignment, check if student has submitted
    if request.user.is_student():
        for assignment in assignments:
            latest = AssignmentSubmission.objects.filter(
                assignment=assignment,
                student=request.user
            ).order_by('-version').first()

            # También considera entrega colaborativa
            if latest is None and assignment.allow_group_work:
                collab = AssignmentCollaborator.objects.filter(
                    submission__assignment=assignment,
                    student=request.user,
                ).select_related('submission').first()
                if collab:
                    latest = collab.submission

            assignment.has_submission = latest is not None
            assignment.latest_submission = latest
            assignment.needs_resubmission = (
                latest is not None and latest.needs_resubmission
            )
    
    # Check if user can manage assignments
    can_manage = (
        course.instructor == request.user or
        request.user in course.collaborators.all() or
        request.user.user_type == 'admin'
    )
    
    context = {
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignments': assignments,
        'can_manage': can_manage,
    }
    return render(request, 'assignments/assignment_list.html', context)


@login_required
@require_http_methods(["GET", "POST"])
def assignment_create(request, course_id, unit_id, tema_id):
    """Create a new assignment"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    
    # Check permissions
    can_manage = (
        course.instructor == request.user or
        request.user in course.collaborators.all() or
        request.user.user_type == 'admin'
    )
    
    if not can_manage:
        messages.error(request, 'Solo el instructor, colaboradores o administradores pueden crear tareas.')
        return redirect('assignments:assignment_list', course_id=course_id, unit_id=unit_id, tema_id=tema_id)
    
    if request.method == 'POST':
        form = AssignmentForm(request.POST, user=request.user, course=course, tema=tema)
        if form.is_valid():
            assignment = form.save(commit=False)
            assignment.course = course
            assignment.tema = tema
            assignment.created_by = request.user
            assignment._skip_published_notification = True
            try:
                assignment.save()
                form.save_m2m()

                # Notificaciones de campana (después de save_m2m para respetar target_students)
                if assignment.is_published and not assignment.scheduled_publish_at:
                    from notifications.signals import notify_assignment_bell
                    notify_assignment_bell(assignment)

                # Si se publicó inmediatamente y se solicitó notificación, enviar correos
                if assignment.is_published and not assignment.scheduled_publish_at and assignment.send_notification_email:
                    try:
                        from core.notifications import notify_assignment_published
                        sent = notify_assignment_published(assignment)
                        if sent > 0:
                            messages.success(request, f'Tarea "{assignment.title}" creada y publicada exitosamente. Se enviaron {sent} notificaciones por correo.')
                        else:
                            messages.success(request, f'Tarea "{assignment.title}" creada y publicada exitosamente.')
                    except Exception as e:
                        import logging
                        logger = logging.getLogger(__name__)
                        logger.error(f'Error al enviar notificaciones para tarea {assignment.id}: {e}')
                        messages.success(request, f'Tarea "{assignment.title}" creada exitosamente. (Error al enviar notificaciones)')
                else:
                    if assignment.scheduled_publish_at:
                        messages.success(request, f'Tarea "{assignment.title}" creada exitosamente. Se publicará el {assignment.scheduled_publish_at.strftime("%d/%m/%Y a las %H:%M")}.')
                    else:
                        messages.success(request, f'Tarea "{assignment.title}" creada exitosamente.')
                log_user_activity(
                    action=UserActivityLog.ACTION_ASSIGNMENT_CREATED,
                    actor=request.user,
                    details=f'Tarea "{assignment.title}" creada en "{course.title}"',
                )
                messages.info(
                    request,
                    'Podés agregar material guía opcional (archivo o enlace) desde esta pantalla; no es obligatorio.',
                )
                if request.POST.get('create_and_add_material') == '1':
                    return redirect(
                        'assignments:assignment_material_upload',
                        course_id=course_id,
                        unit_id=unit_id,
                        tema_id=tema_id,
                        assignment_id=assignment.id,
                    )
                return redirect(
                    'assignments:assignment_detail',
                    course_id=course_id,
                    unit_id=unit_id,
                    tema_id=tema_id,
                    assignment_id=assignment.id,
                )
            except ValidationError as e:
                messages.error(request, str(e))
    else:
        form = AssignmentForm(user=request.user, course=course, tema=tema)
    
    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'title': 'Crear Tarea',
    }
    return render(request, 'assignments/assignment_form.html', context)


@login_required
@require_http_methods(["GET", "POST"])
def assignment_edit(request, course_id, unit_id, tema_id, assignment_id):
    """Edit an assignment"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    
    # Check permissions
    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tienes permiso para editar esta tarea.')
        return redirect('assignments:assignment_list', course_id=course_id, unit_id=unit_id, tema_id=tema_id)
    
    if request.method == 'POST':
        form = AssignmentForm(request.POST, instance=assignment, user=request.user, course=course, tema=tema)
        if form.is_valid():
            old_is_published = assignment.is_published
            try:
                assignment = form.save(commit=False)
                assignment._skip_published_notification = True
                assignment.save()
                form.save_m2m()

                # Notificaciones de campana al publicar por primera vez (después de save_m2m)
                if not old_is_published and assignment.is_published and not assignment.scheduled_publish_at:
                    from notifications.signals import notify_assignment_bell
                    notify_assignment_bell(assignment)

                # Si se publicó por primera vez y se solicitó notificación, enviar correos
                if not old_is_published and assignment.is_published and not assignment.scheduled_publish_at and assignment.send_notification_email:
                    try:
                        from core.notifications import notify_assignment_published
                        sent = notify_assignment_published(assignment)
                        if sent > 0:
                            messages.success(request, f'Tarea "{assignment.title}" actualizada y publicada exitosamente. Se enviaron {sent} notificaciones por correo.')
                        else:
                            messages.success(request, f'Tarea "{assignment.title}" actualizada y publicada exitosamente.')
                    except Exception as e:
                        import logging
                        logger = logging.getLogger(__name__)
                        logger.error(f'Error al enviar notificaciones para tarea {assignment.id}: {e}')
                        messages.success(request, f'Tarea "{assignment.title}" actualizada exitosamente. (Error al enviar notificaciones)')
                else:
                    messages.success(request, f'Tarea "{assignment.title}" actualizada exitosamente.')
                log_user_activity(
                    action=UserActivityLog.ACTION_ASSIGNMENT_UPDATED,
                    actor=request.user,
                    details=f'Tarea "{assignment.title}" actualizada en "{course.title}"',
                )
                
                return redirect('assignments:assignment_list', course_id=course_id, unit_id=unit_id, tema_id=tema_id)
            except ValidationError as e:
                messages.error(request, str(e))
    else:
        form = AssignmentForm(instance=assignment, user=request.user, course=course, tema=tema)
    
    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'title': 'Editar Tarea',
    }
    return render(request, 'assignments/assignment_form.html', context)


@login_required
@require_http_methods(["GET", "POST"])
def assignment_delete(request, course_id, unit_id, tema_id, assignment_id):
    """Delete an assignment"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    
    # Check permissions
    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tienes permiso para eliminar esta tarea.')
        return redirect('assignments:assignment_list', course_id=course_id, unit_id=unit_id, tema_id=tema_id)
    
    submission_count = AssignmentSubmission.objects.filter(assignment=assignment).count()

    if request.method == 'POST':
        assignment_title = assignment.title
        log_user_activity(
            action=UserActivityLog.ACTION_ASSIGNMENT_DELETED,
            actor=request.user,
            details=f'Tarea "{assignment_title}" eliminada de "{course.title}"',
        )
        assignment.delete()
        messages.success(request, f'Tarea "{assignment_title}" eliminada exitosamente.')
        return redirect('assignments:assignment_list', course_id=course_id, unit_id=unit_id, tema_id=tema_id)
    
    context = {
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'submission_count': submission_count,
    }
    return render(request, 'assignments/assignment_delete_confirm.html', context)


@login_required
def assignment_detail(request, course_id, unit_id, tema_id, assignment_id):
    """View assignment details - different for teachers and students"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    
    # Check if user can view
    can_view = False
    viewer_is_teacher = can_view_course_as_teacher(request.user, course)
    if viewer_is_teacher:
        can_view = True
    elif request.user.is_student():
        enrollment = Enrollment.objects.filter(
            student=request.user,
            course=course,
            status='approved'
        ).first()
        if enrollment is not None and assignment.is_active and assignment.is_published and tema.is_visible_to_students():
            target_ids = assignment.target_students.values_list('id', flat=True)
            can_view = not target_ids or request.user.id in target_ids
        else:
            can_view = False

    if not can_view:
        messages.error(request, 'No tienes permiso para ver esta tarea.')
        return redirect('assignments:assignment_list', course_id=course_id, unit_id=unit_id, tema_id=tema_id)

    viewing_as_student = getattr(request, 'viewing_as_student', False)
    is_teacher = viewer_is_teacher and not viewing_as_student
    can_manage = assignment.can_be_managed_by(request.user) and not viewing_as_student

    context = {
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'is_teacher': is_teacher,
        'can_manage': can_manage,
        'guide_materials': _guide_materials_for_request_user(request.user, assignment),
    }

    if is_teacher:
        # Teacher view: show submissions from target students (or all enrolled if no target set)
        target_ids = list(assignment.target_students.values_list('id', flat=True))
        enrolled_qs = Enrollment.objects.filter(course=course, status='approved').select_related('student').order_by(
            'student__last_name', 'student__first_name', 'student__username'
        )
        if target_ids:
            enrolled_qs = enrolled_qs.filter(student_id__in=target_ids)
        enrolled_students = list(enrolled_qs)
        students = [enrollment.student for enrollment in enrolled_students]

        from .services import map_effective_submissions
        effective_map = map_effective_submissions(assignment, students)

        # For each student, get their latest submission (own or as collaborator)
        students_with_submissions = []
        submitted_count = 0
        pending_count = 0

        for enrollment in enrolled_students:
            student = enrollment.student
            entry = effective_map.get(student.id, {})
            latest_submission = entry.get('submission')
            is_collaborator = bool(entry.get('is_collaborator'))

            has_submitted = latest_submission is not None
            if has_submitted:
                submitted_count += 1
            else:
                pending_count += 1

            if is_collaborator and latest_submission is not None:
                submission_count = latest_submission.version
            else:
                submission_count = AssignmentSubmission.objects.filter(
                    assignment=assignment,
                    student=student,
                ).count()

            students_with_submissions.append({
                'student': student,
                'has_submitted': has_submitted,
                'latest_submission': latest_submission,
                'is_collaborator': is_collaborator,
                'submission_count': submission_count,
            })
        
        context['students_with_submissions'] = students_with_submissions
        context['submitted_count'] = submitted_count
        context['pending_count'] = pending_count
        context['total_students'] = len(students_with_submissions)
        return render(request, 'assignments/assignment_detail_teacher.html', context)
    else:
        # Student view: show their own submissions + submissions they collaborated on
        submissions = AssignmentSubmission.objects.filter(
            assignment=assignment,
            student=request.user
        ).prefetch_related('attachment_files').order_by('-version')

        collaborated_submission = None
        if not submissions.exists() and assignment.allow_group_work:
            from .services import get_effective_submission
            effective, is_collaborator = get_effective_submission(assignment, request.user)
            if is_collaborator and effective is not None:
                collaborated_submission = effective

        # Check if can submit (fecha + política de la tarea + no evaluada sin reentrega)
        latest_for_lock = submissions.first() or collaborated_submission
        submission_closed = latest_for_lock is not None and latest_for_lock.is_closed_for_student
        upload_enabled = assignment.upload_enabled_for(latest_for_lock)
        can_submit = upload_enabled and assignment.is_submission_allowed() and not submission_closed
        context['submission_closed'] = submission_closed
        context['upload_enabled'] = upload_enabled
        is_late = assignment.is_late_submission()

        # Get collaborators for the latest submission shown
        if assignment.allow_group_work:
            ref_submission = submissions.first() or collaborated_submission
            if ref_submission:
                collaborators = AssignmentCollaborator.objects.filter(
                    submission=ref_submission
                ).select_related('student')
                context['collaborators'] = collaborators

        context['submissions'] = submissions
        context['collaborated_submission'] = collaborated_submission
        context['can_submit'] = can_submit
        context['is_late'] = is_late

        # ── Conversación y devolución ────────────────────────────────────────
        # Determinar la entrega de referencia (la más reciente propia o colaborativa)
        active_submission = submissions.first() or collaborated_submission
        if active_submission:
            # Cargar comentarios de nivel raíz con sus respuestas
            comments = AssignmentComment.objects.filter(
                submission=active_submission,
                parent_comment__isnull=True,
            ).select_related('user').prefetch_related('replies__user').order_by('created_at')

            # El alumno puede comentar si es dueño o colaborador
            collab_students = []
            if assignment.allow_group_work:
                collab_students = list(
                    AssignmentCollaborator.objects.filter(
                        submission=active_submission
                    ).values_list('student_id', flat=True)
                )
            can_comment = (
                active_submission.student == request.user or
                request.user.id in collab_students
            )

            # Manejar envío del formulario de comentario
            comment_form = None
            if can_comment and request.method == 'POST' and 'add_comment' in request.POST:
                comment_form = CommentForm(request.POST, submission=active_submission, user=request.user)
                if comment_form.is_valid():
                    new_comment = comment_form.save(commit=False)
                    new_comment.submission = active_submission
                    new_comment.user = request.user
                    new_comment.save()
                    messages.success(request, 'Comentario agregado.')
                    return redirect(
                        'assignments:assignment_detail',
                        course_id=course_id, unit_id=unit_id,
                        tema_id=tema_id, assignment_id=assignment_id,
                    )
            elif can_comment:
                comment_form = CommentForm(submission=active_submission, user=request.user)

            context['active_submission'] = active_submission
            context['comments'] = comments
            context['can_comment'] = can_comment
            context['comment_form'] = comment_form

        return render(request, 'assignments/assignment_detail_student.html', context)


@login_required
@require_http_methods(["GET", "POST"])
def submission_upload(request, course_id, unit_id, tema_id, assignment_id):
    """Upload a submission for an assignment"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    
    # Check if user is student
    if not request.user.is_student():
        messages.error(request, 'Solo los estudiantes pueden entregar tareas.')
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)
    
    # Check if enrolled
    enrollment = Enrollment.objects.filter(
        student=request.user,
        course=course,
        status='approved'
    ).first()
    
    if not enrollment:
        messages.error(request, 'Debes estar inscrito y aprobado en el curso para entregar tareas.')
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)
    
    from .services import get_effective_submission
    latest, _ = get_effective_submission(assignment, request.user)

    # Check if assignment allows student uploads (or the teacher asked this student to resubmit)
    if not assignment.upload_enabled_for(latest):
        messages.error(
            request,
            'Esta tarea no permite que el alumno suba archivos. El docente registra la entrega.',
        )
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)

    # Check if assignment allows submissions by date
    if not assignment.is_submission_allowed():
        messages.error(request, 'Ya no se pueden subir archivos para esta tarea.')
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)

    if latest is not None and latest.is_closed_for_student:
        messages.error(request, 'Tu entrega ya fue evaluada. Solo podés subir una nueva versión si el docente pide reentrega.')
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)

    if request.method == 'POST':
        form = SubmissionForm(request.POST, request.FILES, assignment=assignment, student=request.user)
        if form.is_valid():
            file_list = form.cleaned_data['file_list']
            proto = AssignmentSubmission(assignment=assignment, student=request.user)
            version = proto.get_next_version()
            first_name = os.path.basename(file_list[0].name)
            submission = AssignmentSubmission(
                assignment=assignment,
                student=request.user,
                version=version,
                status='submitted',
                original_filename=first_name,
            )
            if assignment.is_late_submission():
                submission.status = 'submitted'
            try:
                with transaction.atomic():
                    submission.save()
                    for i, uploaded in enumerate(file_list):
                        AssignmentSubmissionFile.objects.create(
                            submission=submission,
                            file=uploaded,
                            original_filename=os.path.basename(uploaded.name),
                            order=i,
                        )
                    # Keep group collaborators across new versions
                    if assignment.allow_group_work and version > 1:
                        previous = (
                            AssignmentSubmission.objects.filter(
                                assignment=assignment,
                                student=request.user,
                                version=version - 1,
                            ).first()
                        )
                        from .services import copy_collaborators
                        copy_collaborators(previous, submission)
                    initial_comment = form.cleaned_data.get('initial_comment')
                    if initial_comment:
                        AssignmentComment.objects.create(
                            submission=submission,
                            user=request.user,
                            comment=initial_comment,
                        )
                n = len(file_list)
                log_user_activity(
                    action=UserActivityLog.ACTION_SUBMISSION_UPLOADED,
                    actor=request.user,
                    details=f'Entrega subida en tarea "{assignment.title}" (v{submission.version}, {n} archivo(s))',
                )
                from django.urls import reverse
                detail_url = reverse(
                    'assignments:assignment_detail',
                    kwargs={
                        'course_id': course_id,
                        'unit_id': unit_id,
                        'tema_id': tema_id,
                        'assignment_id': assignment_id,
                    }
                )
                return redirect(f'{detail_url}?upload_ok=1&version={submission.version}&archivos={n}')
            except ValidationError as e:
                messages.error(request, str(e))
    else:
        form = SubmissionForm(assignment=assignment, student=request.user)
    
    # Check if late
    is_late = assignment.is_late_submission()
    
    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'is_late': is_late,
    }
    return render(request, 'assignments/submission_upload.html', context)


@login_required
@require_http_methods(["GET", "POST"])
def submission_detail(request, course_id, unit_id, tema_id, assignment_id, submission_id):
    """View submission details with all versions and comments"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    submission = get_object_or_404(
        AssignmentSubmission.objects.prefetch_related('attachment_files'),
        id=submission_id,
        assignment=assignment,
    )

    # Check permissions: student can only see their own, teacher/observer can see all
    if request.user.is_student():
        if submission.student != request.user:
            messages.error(request, 'No tienes permiso para ver esta entrega.')
            return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)
    elif not can_view_course_as_teacher(request.user, course):
        messages.error(request, 'No tienes permiso para ver esta entrega.')
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)
    
    # Get all versions of this submission (latest first)
    all_versions = AssignmentSubmission.objects.filter(
        assignment=assignment,
        student=submission.student
    ).prefetch_related('attachment_files').order_by('-version')

    # Redirect to the latest version unless explicitly browsing history
    latest_submission = all_versions.first()
    if latest_submission and submission.id != latest_submission.id and not request.GET.get('v'):
        from django.urls import reverse
        latest_url = reverse(
            'assignments:submission_detail',
            kwargs={
                'course_id': course_id,
                'unit_id': unit_id,
                'tema_id': tema_id,
                'assignment_id': assignment_id,
                'submission_id': latest_submission.id,
            }
        )
        return redirect(with_next(latest_url, safe_next_url(request)))
    
    # Get collaborators if group work
    collaborators = None
    collaborator_students = []
    if assignment.allow_group_work:
        collaborators = AssignmentCollaborator.objects.filter(
            submission=submission
        ).select_related('student')
        collaborator_students = [c.student for c in collaborators]
    
    can_manage = assignment.can_be_managed_by(request.user)
    
    # Get all comments for this submission (top-level only, replies loaded via prefetch)
    comments = AssignmentComment.objects.filter(
        submission=submission,
        parent_comment__isnull=True
    ).select_related('user').prefetch_related('replies__user').order_by('created_at')
    
    # Check if user can comment (student owner, collaborator, or teacher/admin)
    can_comment = False
    if request.user.is_student():
        can_comment = (
            submission.student == request.user or
            request.user in collaborator_students
        )
    elif can_view_course_as_teacher(request.user, course):
        can_comment = can_manage
    
    # Handle comment form submission
    comment_form = None
    if can_comment and request.method == 'POST' and 'add_comment' in request.POST:
        comment_form = CommentForm(request.POST, submission=submission, user=request.user)
        if comment_form.is_valid():
            comment = comment_form.save(commit=False)
            comment.submission = submission
            comment.user = request.user
            comment.save()
            messages.success(request, 'Comentario agregado exitosamente.')
            detail_url = reverse('assignments:submission_detail', kwargs={
                'course_id': course_id, 'unit_id': unit_id, 'tema_id': tema_id,
                'assignment_id': assignment_id, 'submission_id': submission_id,
            })
            return redirect(with_next(detail_url, safe_next_url(request)))
    else:
        comment_form = CommentForm(submission=submission, user=request.user) if can_comment else None
    
    can_manage_collaborators = (
        assignment.allow_group_work and
        (request.user == submission.student or
         request.user.is_teacher() or
         request.user.user_type == 'admin')
    )

    context = {
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'submission': submission,
        'all_versions': all_versions,
        'collaborators': collaborators,
        'can_manage': can_manage,
        'can_manage_collaborators': can_manage_collaborators,
        'comments': comments,
        'can_comment': can_comment,
        'comment_form': comment_form,
        'next_url': safe_next_url(request),
    }
    return render(request, 'assignments/submission_detail.html', context)


@login_required
@require_http_methods(["GET", "POST"])
def submission_feedback(request, course_id, unit_id, tema_id, assignment_id, submission_id):
    """Give feedback on a submission"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    submission = get_object_or_404(
        AssignmentSubmission.objects.prefetch_related('attachment_files'),
        id=submission_id,
        assignment=assignment,
    )

    # Check permissions
    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tienes permiso para dar feedback en esta entrega.')
        return redirect('assignments:submission_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)
    
    if request.method == 'POST':
        form = FeedbackForm(request.POST, assignment=assignment)
        if form.is_valid():
            submission.feedback = form.cleaned_data.get('feedback', '')
            submission.needs_resubmission = form.cleaned_data.get('needs_resubmission', False)
            submission.feedback_given_at = timezone.now()
            submission.feedback_given_by = request.user

            if assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
                submission.grade_score = form.cleaned_data.get('grade_score')
                submission.grade_letter = None
            else:
                letter = form.cleaned_data.get('grade_letter') or None
                submission.grade_letter = letter or None
                submission.grade_score = None

            if submission.needs_resubmission:
                submission.status = 'returned'
            else:
                submission.status = 'submitted'

            submission.save()
            messages.success(request, 'Evaluación guardada exitosamente.')
            detail_url = reverse('assignments:submission_detail', kwargs={
                'course_id': course_id, 'unit_id': unit_id, 'tema_id': tema_id,
                'assignment_id': assignment_id, 'submission_id': submission_id,
            })
            return redirect(with_next(detail_url, safe_next_url(request)))
    else:
        initial = {
            'feedback': submission.feedback,
            'needs_resubmission': submission.needs_resubmission,
        }
        if assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
            initial['grade_score'] = submission.grade_score
        else:
            initial['grade_letter'] = submission.grade_letter or ''
        form = FeedbackForm(initial=initial, assignment=assignment)
    
    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'submission': submission,
        'next_url': safe_next_url(request),
    }
    return render(request, 'assignments/submission_feedback.html', context)


@login_required
@require_http_methods(["POST"])
def submission_teacher_mark(request, course_id, unit_id, tema_id, assignment_id, student_id):
    """Docente registra entrega (sin archivo) y puntualidad."""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    student = get_object_or_404(User, id=student_id, user_type='student')

    detail_redirect = redirect(
        'assignments:assignment_detail',
        course_id=course_id,
        unit_id=unit_id,
        tema_id=tema_id,
        assignment_id=assignment_id,
    )

    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tenés permiso para registrar entregas en esta tarea.')
        return detail_redirect

    if assignment.allow_student_upload:
        messages.error(
            request,
            'Esta tarea permite subida del alumno. Desactivá esa opción para registrar entregas manualmente.',
        )
        return detail_redirect

    enrollment = Enrollment.objects.filter(
        course=course,
        student=student,
        status='approved',
    ).first()
    if not enrollment:
        messages.error(request, 'El alumno no está inscrito en este curso.')
        return detail_redirect

    target_ids = list(assignment.target_students.values_list('id', flat=True))
    if target_ids and student.id not in target_ids:
        messages.error(request, 'El alumno no es destinatario de esta tarea.')
        return detail_redirect

    form = TeacherMarkSubmissionForm(request.POST, assignment=assignment)
    if not form.is_valid():
        messages.error(request, 'Datos inválidos al registrar la entrega.')
        return detail_redirect

    on_time = form.cleaned_data['on_time'] == '1'
    now = timezone.now()
    grade_provided = False
    if assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
        grade_score = form.cleaned_data.get('grade_score')
        grade_letter = None
        grade_provided = grade_score is not None
    else:
        grade_letter = form.cleaned_data.get('grade_letter') or None
        grade_score = None
        grade_provided = bool(grade_letter)

    existing = (
        AssignmentSubmission.objects.filter(assignment=assignment, student=student)
        .order_by('-version')
        .first()
    )

    try:
        with transaction.atomic():
            if existing and existing.is_teacher_marked and not existing.has_files():
                existing.teacher_marked_on_time = on_time
                existing.teacher_marked_at = now
                existing.teacher_marked_by = request.user
                existing.status = 'submitted'
                existing.needs_resubmission = False
                update_fields = [
                    'teacher_marked_on_time',
                    'teacher_marked_at',
                    'teacher_marked_by',
                    'status',
                    'needs_resubmission',
                ]
                if grade_provided:
                    if assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
                        existing.grade_score = grade_score
                        existing.grade_letter = None
                    else:
                        existing.grade_letter = grade_letter
                        existing.grade_score = None
                    update_fields.extend(['grade_score', 'grade_letter'])
                existing.save(update_fields=update_fields)
                submission = existing
            else:
                proto = AssignmentSubmission(assignment=assignment, student=student)
                submission = AssignmentSubmission(
                    assignment=assignment,
                    student=student,
                    version=proto.get_next_version(),
                    status='submitted',
                    is_teacher_marked=True,
                    teacher_marked_on_time=on_time,
                    teacher_marked_at=now,
                    teacher_marked_by=request.user,
                    original_filename='',
                )
                if grade_provided:
                    if assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
                        submission.grade_score = grade_score
                    else:
                        submission.grade_letter = grade_letter
                submission.save()
    except ValidationError as e:
        messages.error(request, str(e))
        return detail_redirect

    puntualidad = 'a tiempo' if on_time else 'fuera de término'
    grade_msg = ''
    if grade_provided:
        if assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
            grade_msg = f' Nota: {grade_score}.'
        else:
            grade_msg = f' Nota: {grade_letter}.'
    messages.success(
        request,
        f'Entrega de {student.get_full_name() or student.username} registrada ({puntualidad}).{grade_msg}',
    )
    log_user_activity(
        action=UserActivityLog.ACTION_SUBMISSION_UPLOADED,
        actor=request.user,
        details=(
            f'Entrega registrada por docente en tarea "{assignment.title}" '
            f'para {student.username} ({puntualidad}, v{submission.version})'
        ),
    )
    return detail_redirect


@login_required
@require_http_methods(["GET", "POST"])
def collaborator_add(request, course_id, unit_id, tema_id, assignment_id, submission_id):
    """Add a collaborator to a submission (for group work)"""
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    submission = get_object_or_404(AssignmentSubmission, id=submission_id, assignment=assignment)
    
    # Check if assignment allows group work
    if not assignment.allow_group_work:
        messages.error(request, 'Esta tarea no permite trabajo en grupo.')
        return redirect('assignments:submission_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)
    
    # Check if user is the student who submitted, or a teacher/admin
    is_teacher_or_admin = request.user.is_teacher() or request.user.user_type == 'admin'
    if request.user != submission.student and not is_teacher_or_admin:
        messages.error(request, 'Solo el estudiante que entregó puede agregar colaboradores.')
        return redirect('assignments:submission_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)

    if request.method == 'POST':
        form = CollaboratorForm(request.POST, submission=submission, current_student=submission.student)
        if form.is_valid():
            collaborator = form.cleaned_data['collaborator']
            AssignmentCollaborator.objects.get_or_create(
                submission=submission,
                student=collaborator,
            )
            # Also attach to the owner's latest version so status/grades stay in sync
            latest = (
                AssignmentSubmission.objects.filter(
                    assignment=assignment,
                    student=submission.student,
                )
                .order_by('-version')
                .first()
            )
            if latest and latest.id != submission.id:
                AssignmentCollaborator.objects.get_or_create(
                    submission=latest,
                    student=collaborator,
                )
            name = collaborator.get_full_name() or collaborator.username
            messages.success(request, f'Colaborador "{name}" agregado exitosamente.')
            return redirect('assignments:submission_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)
    else:
        form = CollaboratorForm(submission=submission, current_student=submission.student)

    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'submission': submission,
    }
    return render(request, 'assignments/collaborator_add.html', context)


@login_required
@require_http_methods(["POST"])
def collaborator_remove(request, course_id, unit_id, tema_id, assignment_id, submission_id, collaborator_id):
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    submission = get_object_or_404(AssignmentSubmission, id=submission_id, assignment=assignment)
    collaborator = get_object_or_404(AssignmentCollaborator, id=collaborator_id, submission=submission)

    is_teacher_or_admin = request.user.is_teacher() or request.user.user_type == 'admin'
    if request.user != submission.student and not is_teacher_or_admin:
        messages.error(request, 'No tenés permiso para quitar colaboradores.')
        return redirect('assignments:submission_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)

    name = collaborator.student.get_full_name() or collaborator.student.username
    collaborator.delete()
    messages.success(request, f'Colaborador "{name}" quitado de la entrega.')
    return redirect('assignments:submission_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)


def _submission_serve_file(request, course_id, unit_id, tema_id, assignment_id, submission_id, attachment_id, *, inline):
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    submission = get_object_or_404(AssignmentSubmission, id=submission_id, assignment=assignment)

    if request.user.is_student():
        if submission.student != request.user:
            messages.error(request, 'No tienes permiso para ver esta entrega.')
            return redirect(
                'assignments:assignment_detail',
                course_id=course_id,
                unit_id=unit_id,
                tema_id=tema_id,
                assignment_id=assignment_id,
            )
    elif not can_view_course_as_teacher(request.user, course):
        messages.error(request, 'No tienes permiso para ver esta entrega.')
        return redirect(
            'assignments:assignment_detail',
            course_id=course_id,
            unit_id=unit_id,
            tema_id=tema_id,
            assignment_id=assignment_id,
        )

    ff, filename = _resolve_submission_file_field(submission, attachment_id)
    if not ff:
        raise Http404('Archivo no encontrado.')
    try:
        response = _http_response_from_uploaded_file(ff, filename, inline=inline)
        if inline:
            log_user_activity(
                action=UserActivityLog.ACTION_SUBMISSION_VIEWED,
                actor=request.user,
                details=f'Entrega visualizada de tarea "{assignment.title}"',
            )
        else:
            log_user_activity(
                action=UserActivityLog.ACTION_SUBMISSION_DOWNLOADED,
                actor=request.user,
                details=f'Entrega descargada de tarea "{assignment.title}"',
            )
        return response
    except FileNotFoundError:
        raise Http404('Archivo no encontrado.') from None


@login_required
def submission_view(request, course_id, unit_id, tema_id, assignment_id, submission_id):
    """Ver en el navegador el primer archivo o el indicado por URL de adjunto."""
    return _submission_serve_file(
        request, course_id, unit_id, tema_id, assignment_id, submission_id, None, inline=True
    )


@login_required
def submission_attachment_view(request, course_id, unit_id, tema_id, assignment_id, submission_id, attachment_id):
    return _submission_serve_file(
        request,
        course_id,
        unit_id,
        tema_id,
        assignment_id,
        submission_id,
        attachment_id,
        inline=True,
    )


@login_required
def submission_download(request, course_id, unit_id, tema_id, assignment_id, submission_id):
    return _submission_serve_file(
        request, course_id, unit_id, tema_id, assignment_id, submission_id, None, inline=False
    )


@login_required
def submission_attachment_download(request, course_id, unit_id, tema_id, assignment_id, submission_id, attachment_id):
    return _submission_serve_file(
        request,
        course_id,
        unit_id,
        tema_id,
        assignment_id,
        submission_id,
        attachment_id,
        inline=False,
    )


@login_required
def submission_docx_viewer(request, course_id, unit_id, tema_id, assignment_id, submission_id, attachment_id=None):
    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    submission = get_object_or_404(AssignmentSubmission, id=submission_id, assignment=assignment)

    if request.user.is_student():
        if submission.student != request.user:
            messages.error(request, 'No tienes permiso para ver esta entrega.')
            return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)
    elif not can_view_course_as_teacher(request.user, course):
        messages.error(request, 'No tienes permiso para ver esta entrega.')
        return redirect('assignments:assignment_detail', course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id)

    _, filename = _resolve_submission_file_field(submission, attachment_id)
    if not filename:
        raise Http404('Archivo no encontrado.')

    kwargs = dict(course_id=course_id, unit_id=unit_id, tema_id=tema_id, assignment_id=assignment_id, submission_id=submission_id)
    if attachment_id is not None:
        kwargs['attachment_id'] = attachment_id
        file_url = reverse('assignments:submission_attachment_view', kwargs=kwargs)
        download_url = reverse('assignments:submission_attachment_download', kwargs=kwargs)
    else:
        file_url = reverse('assignments:submission_view', kwargs=kwargs)
        download_url = reverse('assignments:submission_download', kwargs=kwargs)

    return render(request, 'assignments/docx_viewer.html', {
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'submission': submission,
        'filename': filename,
        'file_url': file_url,
        'download_url': download_url,
        'is_docx': filename.lower().endswith('.docx'),
    })


def _assignment_material_redirect_kwargs(course_id, unit_id, tema_id, assignment_id):
    return {
        'course_id': course_id,
        'unit_id': unit_id,
        'tema_id': tema_id,
        'assignment_id': assignment_id,
    }


@login_required
@require_http_methods(['GET', 'POST'])
def assignment_material_upload(request, course_id, unit_id, tema_id, assignment_id):
    from django.urls import reverse
    from units.forms import MaterialUploadForm

    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    kw = _assignment_material_redirect_kwargs(course_id, unit_id, tema_id, assignment_id)

    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tenés permiso para subir material guía en esta tarea.')
        return redirect('assignments:assignment_detail', **kw)

    if request.method == 'POST':
        post_data = request.POST.copy()
        post_data['title'] = assignment.title
        post_data['description'] = assignment.description
        form = MaterialUploadForm(
            post_data,
            request.FILES,
            user=request.user,
            course=course,
            tema=tema,
            assignment=assignment,
        )
        if form.is_valid():
            material = form.save(commit=False)
            material.course = course
            material.tema = tema
            material.uploaded_by = request.user
            material.material_type = form.cleaned_data['material_type']

            if material.material_type == 'file' and material.file:
                if not material.original_filename:
                    material.original_filename = os.path.basename(material.file.name)

            material.save()

            if material.is_published and not material.scheduled_publish_at and material.send_notification_email:
                try:
                    from core.notifications import notify_material_published
                    sent = notify_material_published(material)
                    if sent > 0:
                        messages.success(
                            request,
                            f'Material guía "{material.title}" subido y publicado. Se enviaron {sent} notificaciones por correo.',
                        )
                    else:
                        messages.success(
                            request,
                            f'Material guía "{material.title}" subido y publicado exitosamente.',
                        )
                except Exception as e:
                    import logging
                    logger = logging.getLogger(__name__)
                    logger.error('Error al enviar notificaciones para material %s: %s', material.id, e)
                    messages.success(
                        request,
                        f'Material guía "{material.title}" subido. (Error al enviar notificaciones)',
                    )
            else:
                if material.scheduled_publish_at:
                    messages.success(
                        request,
                        f'Material guía "{material.title}" guardado. Se publicará el '
                        f'{material.scheduled_publish_at.strftime("%d/%m/%Y a las %H:%M")}.',
                    )
                else:
                    messages.success(request, f'Material guía "{material.title}" subido exitosamente.')
            log_user_activity(
                action=UserActivityLog.ACTION_MATERIAL_UPLOADED,
                actor=request.user,
                details=f'Material guía "{material.title}" en tarea "{assignment.title}" / {course.title}',
            )
            return redirect('assignments:assignment_detail', **kw)
    else:
        form = MaterialUploadForm(
            user=request.user,
            course=course,
            tema=tema,
            assignment=assignment,
        )

    material_cancel_url = reverse('assignments:assignment_detail', kwargs=kw)
    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'title': 'Subir material guía',
        'material_cancel_url': material_cancel_url,
    }
    return render(request, 'units/material_upload.html', context)


@login_required
@require_http_methods(['GET', 'POST'])
def assignment_material_edit(request, course_id, unit_id, tema_id, assignment_id, material_id):
    from django.urls import reverse
    from materials.models import Material
    from units.forms import MaterialEditForm

    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    material = get_object_or_404(
        Material,
        id=material_id,
        assignment=assignment,
        tema=tema,
        course=course,
    )
    kw = _assignment_material_redirect_kwargs(course_id, unit_id, tema_id, assignment_id)

    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tenés permiso para editar este material guía.')
        return redirect('assignments:assignment_detail', **kw)

    if request.method == 'POST':
        post_data = request.POST.copy()
        post_data['title'] = assignment.title
        post_data['description'] = assignment.description
        form = MaterialEditForm(
            post_data,
            request.FILES,
            instance=material,
            user=request.user,
            course=course,
            tema=tema,
            assignment=assignment,
        )
        if form.is_valid():
            old_is_published = material.is_published
            material = form.save()
            if not old_is_published and material.is_published and not material.scheduled_publish_at and material.send_notification_email:
                try:
                    from core.notifications import notify_material_published
                    sent = notify_material_published(material)
                    if sent > 0:
                        messages.success(
                            request,
                            f'Material guía "{material.title}" actualizado y publicado. Se enviaron {sent} notificaciones por correo.',
                        )
                    else:
                        messages.success(
                            request,
                            f'Material guía "{material.title}" actualizado y publicado exitosamente.',
                        )
                except Exception as e:
                    import logging
                    logger = logging.getLogger(__name__)
                    logger.error('Error al enviar notificaciones para material %s: %s', material.id, e)
                    messages.success(
                        request,
                        f'Material guía "{material.title}" actualizado. (Error al enviar notificaciones)',
                    )
            else:
                messages.success(request, f'Material guía "{material.title}" actualizado exitosamente.')
            log_user_activity(
                action=UserActivityLog.ACTION_MATERIAL_UPDATED,
                actor=request.user,
                details=f'Material guía "{material.title}" en tarea "{assignment.title}"',
            )
            return redirect('assignments:assignment_detail', **kw)
    else:
        form = MaterialEditForm(
            instance=material,
            user=request.user,
            course=course,
            tema=tema,
            assignment=assignment,
        )

    material_cancel_url = reverse('assignments:assignment_detail', kwargs=kw)
    context = {
        'form': form,
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'material': material,
        'title': 'Editar material guía',
        'material_cancel_url': material_cancel_url,
    }
    return render(request, 'units/material_edit.html', context)


@login_required
@require_http_methods(['GET', 'POST'])
def assignment_material_delete(request, course_id, unit_id, tema_id, assignment_id, material_id):
    from django.urls import reverse
    from materials.models import Material

    course = get_object_or_404(Course, id=course_id)
    unit = get_object_or_404(Unit, id=unit_id, course=course)
    tema = get_object_or_404(Tema, id=tema_id, unit=unit)
    assignment = get_object_or_404(Assignment, id=assignment_id, tema=tema, course=course)
    material = get_object_or_404(
        Material,
        id=material_id,
        assignment=assignment,
        tema=tema,
        course=course,
    )
    kw = _assignment_material_redirect_kwargs(course_id, unit_id, tema_id, assignment_id)

    if not assignment.can_be_managed_by(request.user):
        messages.error(request, 'No tenés permiso para eliminar este material guía.')
        return redirect('assignments:assignment_detail', **kw)

    if request.method == 'POST':
        material_title = material.title
        log_user_activity(
            action=UserActivityLog.ACTION_MATERIAL_DELETED,
            actor=request.user,
            details=f'Material guía "{material_title}" eliminado de tarea "{assignment.title}"',
        )
        material.delete()
        messages.success(request, f'Material guía "{material_title}" eliminado exitosamente.')
        return redirect('assignments:assignment_detail', **kw)

    material_cancel_url = reverse('assignments:assignment_detail', kwargs=kw)
    context = {
        'course': course,
        'unit': unit,
        'tema': tema,
        'assignment': assignment,
        'material': material,
        'has_file': bool(material.file),
        'material_cancel_url': material_cancel_url,
    }
    return render(request, 'units/material_delete_confirm.html', context)
