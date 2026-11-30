# StainDetector — entrega académica

Aplicación de visión artificial para detección y segmentación de defectos en vídeo. La entrega contiene el código Python del detector, las herramientas de anotación y entrenamiento, el módulo de sectorización, la interfaz PLC y las pruebas independientes de la instalación original.

## Contenido

- `app/`: código fuente de la aplicación y sus herramientas.
- `models/best.pt`: modelo entrenado de segmentación usado en el TFG. Es una copia con rutas y datos auxiliares de entrenamiento eliminados; sus parámetros y clases se han conservado.
- `tests/`: pruebas automáticas sin el caso que dependía de un perfil real de la instalación.
- `requirements-local.txt` y `requirements-local-lock.txt`: dependencias principales y versiones del entorno original.
- `Iniciar_Detector_TFG.cmd` e `Instalar_Dependencias_TFG.cmd`: accesos de Windows.

No se incluyen vídeos, imágenes de entrenamiento, anotaciones, datasets, registros, configuraciones de fábrica, documentación PDF ni otros modelos. El uso del modelo para esta entrega ha sido confirmado por el autor. Los pesos derivan del entrenamiento original; el archivo no incluye los datos de entrenamiento.

## Instalación y uso en Windows

1. Instala Python 3.12 y asegúrate de que el comando `py -3.12` está disponible.
2. Ejecuta `Instalar_Dependencias_TFG.cmd`. Descarga paquetes de Internet e instala PyTorch 2.6.0 con CUDA 12.4. Para usar GPU se necesita una GPU NVIDIA y un controlador compatibles; en otros equipos podría ser necesario adaptar la instalación de PyTorch.
3. Ejecuta `Iniciar_Detector_TFG.cmd`. El inicio local desactiva la conexión con PLC, la emisión RTSP y el descubrimiento de red.
4. En **Ajustes → General**, selecciona un vídeo propio. El modelo incluido está preseleccionado. Guarda los ajustes y pulsa **Iniciar**.
5. Para exportar vídeo se necesita FFmpeg disponible en el PATH o instalado en `bin/ffmpeg/bin/`; no se incluyen los binarios.

Las configuraciones y resultados se generan localmente. Antes de compartir cambios, revisa que no incluyan vídeos, rutas privadas, credenciales, reglas o parámetros de instalaciones reales. `.gitignore` excluye los archivos locales habituales, pero no sustituye la revisión de lo que se vaya a añadir a Git.

## Pruebas

Con el entorno instalado, desde la raíz: `.venv\Scripts\python.exe -m pytest -q tests`. Las pruebas de interfaz gráfica requieren un escritorio Windows disponible. Las funciones de red, PLC y exportación dependen de su configuración y de componentes externos; la entrega no incluye equipos, servidor RTSP ni instalaciones originales.

## Dependencias y licencias

Ultralytics y el modelo incluyen referencias a la licencia AGPL-3.0; revisa las condiciones aplicables y las licencias de las demás dependencias antes de redistribuir o publicar. Este repositorio no incluye una licencia propia del código fuente, ya que sus derechos y condiciones de publicación no se han establecido aquí.
