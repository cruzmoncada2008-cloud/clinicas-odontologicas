FROM python:3.14-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# El sistema no corre como root: si alguien lograra ejecutar algo dentro, no podria cambiar el contenedor.
# La imagen base va sin fijar a proposito: asi cada despliegue trae los parches de seguridad de python:3.14-slim
RUN useradd --system --create-home app  # con carpeta propia: gunicorn guarda ahí su socket de control
USER app
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "4", "prototipo:app"]
