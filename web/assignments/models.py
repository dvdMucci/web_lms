from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
import os
import uuid
from datetime import datetime


def assignment_submission_upload_path(instance, filename):
    """Generate serialized filename for legacy AssignmentSubmission.file (deprecated)."""
    ext = os.path.splitext(filename)[1]
    unique_filename = f"{uuid.uuid4().hex}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
    if hasattr(instance, 'original_filename'):
        instance.original_filename = filename
    return f'assignments/submissions/{unique_filename}'


def submission_attachment_upload_path(instance, filename):
    """Ruta almacenamiento para cada archivo de una entrega."""
    ext = os.path.splitext(filename)[1]
    unique_filename = f"{uuid.uuid4().hex}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
    return f'assignments/submissions/{unique_filename}'


class Assignment(models.Model):
    """Model for assignments/tasks created by teachers within themes"""
    EVALUATION_LETTER = 'letter'
    EVALUATION_NUMERIC = 'numeric'
    EVALUATION_TYPE_CHOICES = [
        (EVALUATION_LETTER, 'Letras (R, B, MB, E)'),
        (EVALUATION_NUMERIC, 'Puntaje (0 a 10)'),
    ]
    GRADE_LETTER_R = 'R'
    GRADE_LETTER_B = 'B'
    GRADE_LETTER_MB = 'MB'
    GRADE_LETTER_E = 'E'
    GRADE_LETTER_CHOICES = [
        (GRADE_LETTER_R, 'R — Regular'),
        (GRADE_LETTER_B, 'B — Bueno'),
        (GRADE_LETTER_MB, 'MB — Muy bueno'),
        (GRADE_LETTER_E, 'E — Excelente'),
    ]

    title = models.CharField(max_length=200, verbose_name='Título')
    description = models.TextField(verbose_name='Descripción')
    tema = models.ForeignKey(
        'units.Tema',
        on_delete=models.CASCADE,
        related_name='assignments',
        verbose_name='Tema'
    )
    course = models.ForeignKey(
        'courses.Course',
        on_delete=models.CASCADE,
        related_name='assignments',
        verbose_name='Curso'
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='created_assignments',
        verbose_name='Creado por'
    )
    due_date = models.DateTimeField(verbose_name='Fecha Límite de Entrega')
    final_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Fecha Final (No se pueden subir más archivos después de esta fecha)'
    )
    allow_group_work = models.BooleanField(
        default=False,
        verbose_name='Permitir Trabajo en Grupo'
    )
    allow_student_upload = models.BooleanField(
        default=True,
        verbose_name='Permitir subida de archivos por el alumno',
        help_text=(
            'Si está desactivado, el alumno no puede subir material: '
            'el docente registra la entrega y si fue a tiempo o no.'
        ),
    )
    evaluation_type = models.CharField(
        max_length=20,
        choices=EVALUATION_TYPE_CHOICES,
        default=EVALUATION_LETTER,
        verbose_name='Forma de evaluación',
        help_text='Cómo se califica esta tarea: con letras o con puntaje de 0 a 10.',
    )
    is_active = models.BooleanField(default=True, verbose_name='Activo')
    is_published = models.BooleanField(
        default=False,
        verbose_name='Publicado',
        help_text='Si está desactivado, los estudiantes no podrán ver esta tarea'
    )
    scheduled_publish_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Fecha/Hora de Publicación Programada',
        help_text='Si se establece, la tarea se publicará automáticamente en esta fecha y hora'
    )
    send_notification_email = models.BooleanField(
        default=False,
        verbose_name='Enviar Notificación por Correo',
        help_text='Si está activado, se enviará un correo a los estudiantes cuando se publique la tarea'
    )
    target_students = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name='targeted_assignments',
        verbose_name='Alumnos destinatarios',
        help_text='Si se deja vacío, la tarea es visible para todos los alumnos inscriptos. Si se seleccionan alumnos específicos, solo ellos verán la tarea.'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Creado en')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Actualizado en')

    class Meta:
        verbose_name = 'Tarea'
        verbose_name_plural = 'Tareas'
        ordering = ['due_date', 'created_at']

    def __str__(self):
        return f"{self.title} - {self.tema.title}"

    def clean(self):
        if self.created_by_id is not None:
            User = get_user_model()
            try:
                user = User.objects.get(pk=self.created_by_id)
            except User.DoesNotExist:
                return

            if not (user.is_teacher() or user.user_type == 'admin'):
                raise ValidationError('Solo los profesores pueden crear tareas.')

            # Validate that creator is instructor or collaborator
            if self.course_id is not None:
                from courses.models import Course
                try:
                    course = Course.objects.get(pk=self.course_id)
                except Course.DoesNotExist:
                    return

                is_instructor = course.instructor_id == self.created_by_id
                is_collaborator = self.created_by_id in course.collaborators.values_list('id', flat=True)
                is_admin = user.user_type == 'admin'

                if not (is_instructor or is_collaborator or is_admin):
                    raise ValidationError('Solo el instructor, colaboradores o administradores pueden crear tareas en este curso.')

            if self.tema_id is not None and self.course_id is not None:
                from units.models import Tema
                try:
                    tema = Tema.objects.get(pk=self.tema_id)
                    if tema.unit.course_id != self.course_id:
                        raise ValidationError('El tema debe pertenecer al curso especificado.')
                except Tema.DoesNotExist:
                    return

            # Validate dates
            if self.final_date and self.due_date:
                if self.final_date < self.due_date:
                    raise ValidationError('La fecha final no puede ser anterior a la fecha límite de entrega.')

    def save(self, *args, **kwargs):
        if self.created_by_id is not None:
            self.clean()
        super().save(*args, **kwargs)

    def can_be_managed_by(self, user):
        """Check if user can manage this assignment"""
        return (
            self.course.instructor == user or
            user in self.course.collaborators.all() or
            user.user_type == 'admin'
        )

    def is_submission_allowed(self):
        """Check if submissions are still allowed by date window."""
        from django.utils import timezone
        if self.final_date:
            return timezone.now() <= self.final_date
        return True

    def can_student_upload(self):
        """Whether the student may upload files for this assignment."""
        return self.allow_student_upload and self.is_submission_allowed()

    def upload_enabled_for(self, latest_submission):
        """
        La tarea admite subida del alumno, o el docente le pidió reentrega a este alumno
        (aunque la tarea sea de registro manual por el docente).
        """
        if self.allow_student_upload:
            return True
        return latest_submission is not None and latest_submission.needs_resubmission

    def is_late_submission(self):
        """Check if current time is past due date"""
        from django.utils import timezone
        return timezone.now() > self.due_date


class AssignmentSubmission(models.Model):
    """Model for student submissions of assignments with versioning"""
    STATUS_CHOICES = [
        ('pending', 'Pendiente'),
        ('submitted', 'Entregado'),
        ('returned', 'Devuelto'),
        ('resubmitted', 'Reentregado'),
    ]

    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='submissions',
        verbose_name='Tarea'
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='assignment_submissions',
        verbose_name='Estudiante'
    )
    version = models.PositiveIntegerField(default=1, verbose_name='Versión')
    file = models.FileField(
        upload_to=assignment_submission_upload_path,
        verbose_name='Archivo',
        null=True,
        blank=True,
        help_text='Obsoleto: usar attachment_files. Se mantiene por compatibilidad.',
    )
    original_filename = models.CharField(
        max_length=255,
        blank=True,
        verbose_name='Nombre Original del Archivo'
    )
    submitted_at = models.DateTimeField(auto_now_add=True, verbose_name='Entregado en')
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='submitted',
        verbose_name='Estado'
    )
    feedback = models.TextField(
        blank=True,
        null=True,
        verbose_name='Devolución del Docente'
    )
    needs_resubmission = models.BooleanField(
        default=False,
        verbose_name='Requiere Reentrega'
    )
    feedback_given_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Devolución dada en'
    )
    feedback_given_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='given_feedbacks',
        verbose_name='Devolución dada por'
    )
    is_teacher_marked = models.BooleanField(
        default=False,
        verbose_name='Registrada por el docente',
        help_text='True cuando el docente registró la entrega sin subida del alumno.',
    )
    teacher_marked_on_time = models.BooleanField(
        null=True,
        blank=True,
        verbose_name='Entrega a tiempo (marca docente)',
        help_text='Si no es nulo, prevalece sobre el cálculo automático por fecha.',
    )
    teacher_marked_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Marcada por el docente en',
    )
    teacher_marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='teacher_marked_submissions',
        verbose_name='Marcada por',
    )
    grade_letter = models.CharField(
        max_length=2,
        choices=Assignment.GRADE_LETTER_CHOICES,
        null=True,
        blank=True,
        verbose_name='Nota (letras)',
    )
    grade_score = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name='Nota (0 a 10)',
    )

    class Meta:
        verbose_name = 'Entrega de Tarea'
        verbose_name_plural = 'Entregas de Tareas'
        ordering = ['-submitted_at']
        unique_together = ['assignment', 'student', 'version']

    def __str__(self):
        return f"{self.student.username} - {self.assignment.title} (v{self.version})"

    def clean(self):
        if self.student_id is not None:
            User = get_user_model()
            try:
                user = User.objects.get(pk=self.student_id)
            except User.DoesNotExist:
                return

            if not user.is_student():
                raise ValidationError('Solo los estudiantes pueden entregar tareas.')

            # Validate that student is enrolled in the course
            if self.assignment_id is not None:
                from courses.models import Enrollment
                enrollment = Enrollment.objects.filter(
                    student_id=self.student_id,
                    course_id=self.assignment.course_id,
                    status='approved'
                ).first()
                if not enrollment:
                    raise ValidationError('El estudiante debe estar inscrito y aprobado en el curso.')

    def save(self, *args, **kwargs):
        if self.student_id is not None:
            self.clean()
        super().save(*args, **kwargs)

    def is_late(self):
        """Check if this submission was late (teacher mark overrides auto calc)."""
        if self.teacher_marked_on_time is not None:
            return not self.teacher_marked_on_time
        if not self.submitted_at or not self.assignment.due_date:
            return False
        return self.submitted_at > self.assignment.due_date

    def has_files(self):
        """Whether this submission has any uploaded files."""
        if self.attachment_files.exists():
            return True
        return bool(self.file)

    def has_grade(self):
        """Whether a grade was set according to the assignment evaluation type."""
        if self.assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
            return self.grade_score is not None
        return bool(self.grade_letter)

    def get_grade_display(self):
        """Human-readable grade for the active evaluation type."""
        if self.assignment.evaluation_type == Assignment.EVALUATION_NUMERIC:
            if self.grade_score is None:
                return None
            return str(self.grade_score)
        if not self.grade_letter:
            return None
        return self.grade_letter

    @property
    def is_closed_for_student(self):
        """Evaluada por el docente sin pedir reentrega: el alumno ya no puede subir otra versión."""
        return self.feedback_given_at is not None and not self.needs_resubmission

    def get_next_version(self):
        """Get the next version number for this student's submission"""
        max_version = AssignmentSubmission.objects.filter(
            assignment=self.assignment,
            student=self.student
        ).aggregate(models.Max('version'))['version__max']
        return (max_version or 0) + 1

    @property
    def files_display_names(self):
        """Nombres de archivos para listados (adjuntos o legado)."""
        qs = list(self.attachment_files.all().order_by('order', 'id'))
        if qs:
            return [a.original_filename or os.path.basename(a.file.name) for a in qs]
        if self.file:
            return [self.original_filename or os.path.basename(self.file.name)]
        return []


class AssignmentSubmissionFile(models.Model):
    """Un archivo incluido en una entrega (varios por versión)."""
    submission = models.ForeignKey(
        AssignmentSubmission,
        on_delete=models.CASCADE,
        related_name='attachment_files',
        verbose_name='Entrega',
    )
    file = models.FileField(
        upload_to=submission_attachment_upload_path,
        verbose_name='Archivo',
    )
    original_filename = models.CharField(
        max_length=255,
        blank=True,
        verbose_name='Nombre original',
    )
    order = models.PositiveSmallIntegerField(default=0, verbose_name='Orden')

    class Meta:
        verbose_name = 'Archivo de entrega'
        verbose_name_plural = 'Archivos de entrega'
        ordering = ['order', 'id']

    def __str__(self):
        return self.original_filename or (self.file.name if self.file else '')

    def save(self, *args, **kwargs):
        if self.file and not self.original_filename:
            self.original_filename = os.path.basename(self.file.name)
        super().save(*args, **kwargs)


class AssignmentCollaborator(models.Model):
    """Model for group work collaborators in assignments"""
    submission = models.ForeignKey(
        AssignmentSubmission,
        on_delete=models.CASCADE,
        related_name='collaborators',
        verbose_name='Entrega'
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='collaborated_submissions',
        verbose_name='Estudiante Colaborador'
    )
    added_at = models.DateTimeField(auto_now_add=True, verbose_name='Agregado en')

    class Meta:
        verbose_name = 'Colaborador de Entrega'
        verbose_name_plural = 'Colaboradores de Entregas'
        unique_together = ['submission', 'student']
        ordering = ['added_at']

    def __str__(self):
        return f"{self.student.username} - {self.submission}"

    def clean(self):
        if self.student_id is not None:
            User = get_user_model()
            try:
                user = User.objects.get(pk=self.student_id)
            except User.DoesNotExist:
                return

            if not user.is_student():
                raise ValidationError('Solo los estudiantes pueden ser colaboradores.')

            # Validate that the assignment allows group work
            if self.submission_id is not None:
                if not self.submission.assignment.allow_group_work:
                    raise ValidationError('Esta tarea no permite trabajo en grupo.')

            # Validate that collaborator is enrolled in the course
            if self.submission_id is not None:
                from courses.models import Enrollment
                enrollment = Enrollment.objects.filter(
                    student_id=self.student_id,
                    course_id=self.submission.assignment.course_id,
                    status='approved'
                ).first()
                if not enrollment:
                    raise ValidationError('El colaborador debe estar inscrito y aprobado en el curso.')

    def save(self, *args, **kwargs):
        if self.student_id is not None:
            self.clean()
        super().save(*args, **kwargs)


class AssignmentComment(models.Model):
    """Model for comments/chat on assignment submissions"""
    submission = models.ForeignKey(
        AssignmentSubmission,
        on_delete=models.CASCADE,
        related_name='comments',
        verbose_name='Entrega'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='assignment_comments',
        verbose_name='Usuario'
    )
    comment = models.TextField(verbose_name='Comentario')
    parent_comment = models.ForeignKey(
        'self',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='replies',
        verbose_name='Comentario Padre'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Creado en')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Actualizado en')

    class Meta:
        verbose_name = 'Comentario de Entrega'
        verbose_name_plural = 'Comentarios de Entregas'
        ordering = ['created_at']

    def __str__(self):
        return f"{self.user.username} - {self.submission} - {self.created_at}"

    def clean(self):
        """Validate that user can comment on this submission"""
        if self.user_id is not None and self.submission_id is not None:
            User = get_user_model()
            try:
                user = User.objects.get(pk=self.user_id)
                submission = AssignmentSubmission.objects.get(pk=self.submission_id)
            except (User.DoesNotExist, AssignmentSubmission.DoesNotExist):
                return

            # Check if user is student (owner or collaborator), teacher, or admin
            is_submission_owner = submission.student_id == self.user_id
            is_collaborator = submission.collaborators.filter(student_id=self.user_id).exists()
            is_teacher = submission.assignment.can_be_managed_by(user)
            is_admin = user.user_type == 'admin'

            if not (is_submission_owner or is_collaborator or is_teacher or is_admin):
                raise ValidationError('No tienes permiso para comentar en esta entrega.')

    def save(self, *args, **kwargs):
        if self.user_id is not None and self.submission_id is not None:
            self.clean()
        super().save(*args, **kwargs)


def _safe_delete_fieldfile(fieldfile):
    if not fieldfile:
        return
    try:
        fieldfile.delete(save=False)
    except Exception:
        import logging
        logging.getLogger(__name__).debug(
            'No se pudo borrar fichero del storage (puede que ya no exista).',
        )


def _delete_submission_files_from_storage(submission):
    """Quita del storage todos los archivos de una entrega (adjuntos + legado)."""
    for af in submission.attachment_files.all():
        _safe_delete_fieldfile(af.file)
    _safe_delete_fieldfile(submission.file)


@receiver(pre_delete, sender=Assignment)
def purge_submission_files_when_assignment_deleted(sender, instance, **kwargs):
    """
    Al borrar una tarea, Django puede hacer DELETE masivo en SQL y no disparar
    post_delete en cada adjunto; así los archivos quedarían huérfanos en el bucket.
    Eliminamos explícitamente del storage antes del CASCADE.
    """
    for sub in AssignmentSubmission.objects.filter(assignment=instance).prefetch_related(
        'attachment_files'
    ):
        _delete_submission_files_from_storage(sub)


@receiver(pre_delete, sender=AssignmentSubmission)
def purge_submission_files_when_submission_deleted(sender, instance, **kwargs):
    """Si se borra una entrega suelta (admin, etc.), limpiar storage."""
    _delete_submission_files_from_storage(instance)


@receiver(post_save, sender=AssignmentSubmissionFile)
def check_storage_after_submission_file(sender, instance, created, **kwargs):
    """Verificar umbral de almacenamiento después de subir un archivo de entrega."""
    if created:
        try:
            from core.services.storage import check_storage_threshold_async
            # Suma el tamano al cache y evalua el umbral fuera del request: escanear
            # el bucket aca bloqueaba la subida contra la red de Ashburn.
            check_storage_threshold_async(added_bytes=instance.file.size if instance.file else 0)
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Error al verificar umbral de almacenamiento: {e}")


@receiver(post_delete, sender=AssignmentSubmissionFile)
def delete_submission_attachment_storage(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


@receiver(post_delete, sender=AssignmentSubmission)
def delete_submission_file(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)
