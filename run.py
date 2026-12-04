"""Alternative launcher: double-click this if run.bat is blocked."""
import os, subprocess, sys
os.chdir(os.path.dirname(os.path.abspath(__file__)))
print("Python", sys.version)
try:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])
    subprocess.call([sys.executable, "-m", "pip", "install", "pystray", "pillow"])     # optional: tray icon
    import main
    main.main()
except Exception as e:
    print("\nERROR:", repr(e))
    input("Press Enter to close...")
