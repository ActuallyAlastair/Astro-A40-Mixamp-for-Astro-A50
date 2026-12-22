MixAmp Control
==============
Install: double-click Install.cmd. It installs Python if needed, the packages, the app,
a Start menu shortcut and a startup entry. It also retires the old scripts' startup entries.

Your data (measured profile, chosen outputs) lives in
  %LOCALAPPDATA%\KnobController\MixAmpA50
"Back up my data" in the app saves it all to one zip.

Uninstall: Uninstall.cmd (keeps your data).

Files:
  MixAmpApp.pyw     the window, tray icon, popups, set-up guide
  mixamp_dial.py    the amp on screen: dials, lights, sync guidance
  mixamp_popup.py   the popups over games
  mixamp_host.py    runs the volume control in its own process
  art, fonts        the dial pictures and the typeface (Archivo, SIL Open Font License)
  mixamp_engine.py  measuring and live control (same code as MixAmp-Calibrated.py)
  knob.ps1          the USB dial (presses unchanged; turn right/left = PS5 mode on/off)
