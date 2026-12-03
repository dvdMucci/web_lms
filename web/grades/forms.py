from django import forms

from .models import AcademicSituation, auto_average


class AcademicSituationForm(forms.ModelForm):
    class Meta:
        model = AcademicSituation
        fields = [
            'semester_1_valuation',
            'semester_2_valuation',
            'semester_1_grade',
            'semester_2_grade',
            'average_grade',
        ]
        widgets = {
            'semester_1_valuation': forms.Select(attrs={'class': 'form-select'}),
            'semester_2_valuation': forms.Select(attrs={'class': 'form-select'}),
            'semester_1_grade': forms.NumberInput(attrs={
                'class': 'form-control',
                'min': '0',
                'max': '10',
                'step': '0.01',
            }),
            'semester_2_grade': forms.NumberInput(attrs={
                'class': 'form-control',
                'min': '0',
                'max': '10',
                'step': '0.01',
            }),
            'average_grade': forms.NumberInput(attrs={
                'class': 'form-control',
                'min': '0',
                'max': '10',
                'step': '0.01',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        empty_choice = [('', '— Sin cargar —')]
        self.fields['semester_1_valuation'].required = False
        self.fields['semester_2_valuation'].required = False
        self.fields['semester_1_valuation'].choices = empty_choice + list(
            AcademicSituation.VALUATION_CHOICES
        )
        self.fields['semester_2_valuation'].choices = empty_choice + list(
            AcademicSituation.VALUATION_CHOICES
        )
        self.fields['semester_1_grade'].required = False
        self.fields['semester_2_grade'].required = False
        self.fields['average_grade'].required = False
        self.fields['semester_1_valuation'].label = 'Valoración 1er cuatrimestre'
        self.fields['semester_2_valuation'].label = 'Valoración 2º cuatrimestre'
        self.fields['semester_1_grade'].label = 'Nota 1er cuatrimestre'
        self.fields['semester_2_grade'].label = 'Nota 2º cuatrimestre'
        self.fields['average_grade'].label = 'Promedio'
        self.fields['average_grade'].help_text = (
            'Con 7 o más en ambos cuatrimestres se calcula solo. '
            'Si alguna nota es menor a 7, lo define el docente.'
        )

    def clean(self):
        data = super().clean()
        average = auto_average(data.get('semester_1_grade'), data.get('semester_2_grade'))
        if average is not None:
            data['average_grade'] = average
        return data
