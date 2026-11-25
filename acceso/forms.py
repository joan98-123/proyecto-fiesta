import os
import re

from django import forms
from django.contrib.auth.forms import AuthenticationForm

from .models import Ticket
from .utils import normalizar_celular, normalizar_codigo, normalizar_dni


class RegistroTicketForm(forms.Form):
    apellidos_nombres = forms.CharField(
        max_length=200,
        min_length=3,
        required=True,
        error_messages={
            'required': 'Ingresa tus apellidos y nombres completos.',
            'min_length': 'El nombre debe tener al menos 3 caracteres.',
        },
    )
    codigo_alumno = forms.CharField(
        max_length=10,
        required=False,
    )
    dni = forms.CharField(
        max_length=8,
        min_length=8,
        required=True,
        error_messages={
            'required': 'Ingresa tu DNI de 8 dígitos.',
        },
    )
    celular = forms.CharField(
        max_length=9,
        min_length=9,
        required=True,
        error_messages={
            'required': 'Ingresa tu número de celular de 9 dígitos.',
        },
    )
    metodo_pago = forms.ChoiceField(
        choices=Ticket.MetodoPago.choices,
        required=True,
        initial=Ticket.MetodoPago.YAPE,
    )

    def clean_apellidos_nombres(self):
        val = re.sub(r'\s+', ' ', (self.cleaned_data.get('apellidos_nombres') or '').strip())
        if not re.match(r"^[A-Za-zÁÉÍÓÚáéíóúÑñÜü'.,\-\s]{3,200}$", val):
            raise forms.ValidationError('Ingresa un nombre válido (solo letras y espacios).')
        return val.upper()

    def clean_codigo_alumno(self):
        val = normalizar_codigo(self.cleaned_data.get('codigo_alumno', ''))
        if val and not re.match(r'^\d{10}$', val):
            raise forms.ValidationError('El Código de Alumno debe tener exactamente 10 dígitos numéricos.')
        return val

    def clean_dni(self):
        val = normalizar_dni(self.cleaned_data.get('dni', ''))
        if not re.match(r'^\d{8}$', val):
            raise forms.ValidationError('El DNI debe tener exactamente 8 dígitos numéricos.')
        return val

    def clean_celular(self):
        val = normalizar_celular(self.cleaned_data.get('celular', ''))
        if not re.match(r'^9\d{8}$', val):
            raise forms.ValidationError('El celular debe tener 9 dígitos y empezar con 9.')
        return val


class ConsultaTicketForm(forms.Form):
    dni = forms.CharField(max_length=8, required=True)
    codigo_o_celular = forms.CharField(max_length=30, required=True)

    def clean_dni(self):
        val = normalizar_dni(self.cleaned_data.get('dni', ''))
        if not re.match(r'^\d{8}$', val):
            raise forms.ValidationError('El DNI debe tener 8 dígitos numéricos.')
        return val

    def clean_codigo_o_celular(self):
        val = normalizar_codigo(self.cleaned_data.get('codigo_o_celular', ''))
        if len(val) < 3:
            raise forms.ValidationError('Ingresa tu Código de Alumno (o tu Celular si eres externo).')
        return val


class ImportarPadronForm(forms.Form):
    archivo = forms.FileField(required=True)

    def clean_archivo(self):
        f = self.cleaned_data['archivo']
        ext = os.path.splitext(f.name or '')[1].lower()
        if ext not in ('.csv', '.xlsx', '.db', '.sqlite', '.sqlite3'):
            raise forms.ValidationError('Solo se permiten archivos .csv, .xlsx o .db.')
        if f.size > 10 * 1024 * 1024:
            raise forms.ValidationError('El archivo supera el límite máximo de 10 MB.')
        return f


class StaffLoginForm(AuthenticationForm):
    username = forms.CharField(
        label='Usuario',
        max_length=150,
        widget=forms.TextInput(attrs={'autocomplete': 'username', 'placeholder': 'Usuario staff'}),
    )
    password = forms.CharField(
        label='Contraseña',
        widget=forms.PasswordInput(attrs={'autocomplete': 'current-password', 'placeholder': '••••••••'}),
    )
