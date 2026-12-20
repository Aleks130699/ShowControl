"""Рисует app.ico для .exe (вызывается из build_exe.bat)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))
from shell import make_icon

make_icon("idle", 256).save("app.ico", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)])
print("app.ico готов")
