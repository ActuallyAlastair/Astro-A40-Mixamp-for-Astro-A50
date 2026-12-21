MixAmp Control
==============
Install: double-click Install.cmd. It installs Python if needed, the packages, the app,
a Start menu shortcut and a startup entry. It also retires the old scripts' startup entries.

Your data (measured profile, chosen outputs) lives in
  %LOCALAPPDATA%\KnobController\MixAmpA50
"Back up my data" in the app saves it all to one zip.

Uninstall: Uninstall.cmd (keeps your data).

Files:
  MixAmpApp.pyw     the window, tray icon, set-up guide
  mixamp_engine.py  measuring and live control (same code as MixAmp-Calibrated.py)
  knob.ps1          the USB dial (presses unchanged; turn right/left = PS5 mode on/off)
