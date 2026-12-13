<p align="center">
  <img src="static/logo-uam.png" alt="UAM" height="80">
</p>

<h1 align="center">Clínicas Odontológicas</h1>

<p align="center">
  Sistema web de gestión clínica para la Facultad de Odontología de la Universidad Americana (UAM), Nicaragua.<br>
  <a href="https://clinicas-odontologicas-uam.fly.dev">clinicas-odontologicas-uam.fly.dev</a>
</p>

---

## De qué trata

Las clínicas de la Facultad de Odontología llevaban los expedientes, las citas y los controles en papel. Este sistema
los reemplaza por una sola aplicación web: cada estudiante lleva a sus pacientes desde el registro hasta el alta, el
profesor supervisa y aprueba cada paso, y la Facultad administra las clínicas, los cobros y los materiales.

Funciona en computadora, tableta y celular, desde el navegador y sin instalar nada.

![Plano de las clínicas](documentacion/capturas/09-salas-facultad.png)

## Quién lo usa

| Estudiante | Profesor | Facultad |
|---|---|---|
| Entra al grupo de su profesor con un código QR | Genera los códigos QR de sus grupos | Crea las cuentas y los grupos |
| Registra pacientes y llena la historia clínica | Aprueba o rechaza pacientes con observaciones | Asigna los turnos clínicos |
| Toma el consentimiento firmado en la tableta | Aprueba las citas y los tratamientos de sus estudiantes | Lleva el plano de las 50 clínicas y sus fallas |
| Llena el odontograma (UAM-F0-001) y el periodontograma con fotos y radiografías | Revisa y aprueba los odontogramas y periodontogramas | Maneja el tarifario, el inventario y el estado de cuenta de cada estudiante |
| Agenda citas sin choques de clínica ni de horario | Firma los requisitos y llena la evaluación por cortes | Consulta la bitácora de todo lo que pasa en el sistema |
| Ve su estado de cuenta e imprime sus comprobantes y su formato de requisitos | | Registra los pagos en caja de los estudiantes |
| Envía recordatorios por WhatsApp | Ve solo a los estudiantes de sus grupos | Ve todo el sistema |

## El recorrido de un paciente

1. **Registro.** El estudiante registra al paciente y la razón de su consulta; el profesor lo aprueba.
2. **Consentimiento.** El paciente firma el consentimiento informado en la tableta.
3. **Historia clínica, odontograma y periodontograma.** Se llenan con fotos y radiografías, con los formatos de la
   Facultad (odontograma inicial y de tratamiento con su índice CPO-D; periodontograma con dos exámenes y su hoja 2),
   y el sistema avisa de alergias y presión alta.
4. **Plan de tratamiento.** Se organiza por fases y cada tratamiento lo aprueba el profesor.
5. **Citas.** Se agendan en una clínica libre, de lunes a sábado de 07:00 a 16:00; el paciente confirma por WhatsApp.
6. **Cobro.** Cada tratamiento realizado y cada material entregado se carga al estado de cuenta del estudiante, con su
   comprobante; la Facultad registra los pagos en caja y el profesor firma los requisitos.
7. **Alta.** El paciente sale con sus indicaciones y su expediente completo queda disponible en PDF.

| Expediente | En el celular |
|---|---|
| ![Expediente](documentacion/capturas/04-expediente.png) | ![Celular](documentacion/capturas/24-pacientes-celular.png) |

## Seguridad y datos de pacientes

- Cada quien ve solo lo que le toca: el estudiante, sus pacientes; el profesor, los de sus estudiantes.
- Contraseñas cifradas, conexión segura, bloqueo tras 5 intentos fallidos y cierre de sesión a los 15 minutos.
- Las fotos y radiografías se guardan en un almacén privado y se abren con un enlace que vence en 5 minutos.
- Toda acción queda en una bitácora que no se puede editar ni borrar.
- Respaldo automático diario de la base de datos.
- El consentimiento informado incluye la autorización del paciente según la Ley N.º 787 de Protección de Datos
  Personales ([detalle](documentacion/legal/proteccion-de-datos-ley-787.md)).

## Con qué está hecho

Python con Flask, base de datos PostgreSQL, almacén privado para archivos, publicado en Fly.io y con recordatorios
por la API de WhatsApp Business.

## Documentos

| Documento | Contenido |
|---|---|
| [Diagrama de casos de uso](documentacion/diagramas/diagrama-casos-de-uso.png) | Qué hace cada tipo de usuario |
| [Diagrama entidad-relación](documentacion/diagramas/diagrama-entidad-relacion.png) | Modelo de datos |
| [Plan de pruebas](documentacion/pruebas/plan-de-pruebas.md) | Usabilidad, rendimiento, portabilidad y disponibilidad |
| [Protección de datos](documentacion/legal/proteccion-de-datos-ley-787.md) | Cómo cumple el sistema la Ley N.º 787 |

## Autores

Camilo Moncada, Miguel Suárez y Reynaldo Mondragón.

## Derechos

© 2026 Equipo de desarrollo de Clínicas Odontológicas. Todos los derechos reservados.

El código se puede consultar en este repositorio, pero no se permite copiarlo, modificarlo, distribuirlo ni usarlo
sin autorización escrita de sus autores.
