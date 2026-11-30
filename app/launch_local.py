"""Start the existing application with its independent TFG configuration."""
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parent.parent
os.environ['STAINDETECTOR_LOCAL'] = '1'
os.environ['YOLO_CONFIG_DIR'] = str(ROOT / 'data' / 'ultralytics_local')
os.environ['YOLO_OFFLINE'] = 'true'
os.environ['YOLO_AUTOINSTALL'] = 'false'
os.chdir(ROOT)
(ROOT / 'resultados').mkdir(exist_ok=True)
(ROOT / 'data' / 'ultralytics_local').mkdir(parents=True, exist_ok=True)

if __name__ == '__main__':
    from init import main
    main()
