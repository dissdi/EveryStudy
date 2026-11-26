from pathlib import Path
import sys
root=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(root))
import uvicorn
uvicorn.run('app.main:app',host='127.0.0.1',port=8765,log_level='info',workers=1)
