<img src="mixamp.png" width="96" alt="MixAmp Control logo">

# MixAmp Control

Hello! I made this app so I could use the **Astro MixAmp Pro TR** (the one that comes with the Astro A40 TR) with the **Astro A50** headset.

On their own, the MixAmp's big dial does nothing to the A50. This app makes it the A50's volume knob. I've also added some extra things, like switching between the headset and speakers, and a few other bits.

## What it does

- **Big dial = A50 volume.** Turn the MixAmp's big dial and the A50 follows. The A50's own wheel still works too.
- **Small Game/Voice dial = headset or speakers.** On GAME, the big dial sets the A50. On VOICE, Windows switches to the speakers and the big dial sets their volume.
- **Easy resync.** After switching, turn the big dial down to 0 once. Then it takes over. It never jumps the volume up.
- **PS5 mode.** The app goes quiet, so the MixAmp works as a normal amp. I use it to play PS5 audio through my speakers, with the PS5 controller plugged into the MixAmp's AUX.
- **On-screen popups.** A small popup shows "PS5 mode ON" or "OFF", and "Headset" or "Speakers" when you switch. It doesn't steal focus from games.
- **USB dial (optional).** I have a cheap USB dial (ELFJMZP). Tap = play/pause, hold = next track, double tap = lock the PC, turn right = PS5 mode on, turn left = PS5 mode off.
- **A proper window.** A picture of the MixAmp shows where the dial is and where the dead zones are. There's also a set-up guide, set-up checks, and backup and restore.
- **Starts with Windows.** It sits quietly by the clock.

## Why this is here

This is mainly for future me, so I can download it again on a new PC.

But I'm sharing it in case someone like me has bought a new Astro A50 and wants to keep using the nicely ergonomic MixAmp. I know that's probably pretty rare!

## How it works

The MixAmp doesn't tell the PC where its big dial is. So the app finds out a sneaky way:

1. The app plays quiet test tones into the MixAmp over USB. They're at 19–21 kHz, too high to hear.
2. A cable takes the MixAmp's headphone output back into the PC's line-in.
3. The big dial changes how loud the tones come back. That tells the app where the dial is.
4. The app then sets the A50's volume over USB (or the speakers' volume in Windows).

You measure the dials once when you set it up. It takes about 3 minutes, and the app shows you what to do.

## What you need

- A Windows 11 PC with a line-in or mic jack. Mine is a Gigabyte Z690 AORUS ELITE AX with Realtek audio (ALC1220-VB). Other PCs should work, but I've only tested mine.
- An Astro A50 Gen 5 with its base station on USB, in PC mode.
- An Astro MixAmp Pro TR on USB, in PC mode (the ring round the power button is white).
- A plain 3.5 mm stereo cable, from the MixAmp's headphone jack to the PC's rear mic jack.
- Optional: speakers. Plug them into the headphone jack on the **front** of the PC case.
- Optional: the USB dial (ELFJMZP, VID_BCD0&PID_1100). A different dial won't work without editing `knob.ps1`. Without one, use the PS5 mode button in the app.

## Install

1. Click **Code > Download ZIP** and unzip it.
2. Double-click **Install.cmd**. It installs Python (if you don't have it), the parts the app needs, a Start menu shortcut and a startup entry.
3. Open **MixAmp Control** and press **Set-up guide**. Do the wiring and the Realtek settings it lists.
4. Press **Measure the dials** and follow the picture (about 3 minutes).
5. Press **Pick outputs**. Headset = Headphones (A50 Game). Speakers = Realtek HD Audio 2nd output.

That's it.

## Please don't

- Press the MixAmp's EQ or Dolby buttons. They change the test tones, so the dial reads wrong. If you press one by accident, press it again.
- Plug anything into the MixAmp's AUX, except in PS5 mode.
- Change the Line In level after measuring. If you do, measure again.

## Good to know

- **Dead zones.** Below about 10 o'clock the MixAmp is silent, so the app reads 0. Above about 2 o'clock it stops getting louder, so the app reads full. The picture in the app shows the usable arc.
- **Speakers on the front jack.** On my PC, the rear speaker jack picked up a faint "meow" from the line-in. The front case jack fixed it. In Realtek Audio Console, keep "Make internal and external output devices playback two different streams" turned on.
- **PS5 mode.** Turn PS5 mode on *before* plugging the speakers into the MixAmp. Then move the speakers from the PC to the MixAmp's headphone jack. Going through the PC adds a whine.
- **Fullscreen games.** Games in exclusive fullscreen hide the popups. Borderless or windowed games are fine.

## Note to future me

- Your measurements from December 2026 are in `my-dial-measurements`.
- **Same PC:** press **Restore data** in the app and pick `MixAmp-Backup-20261221.zip`.
- **New PC:** just measure again. A different PC changes the levels, so the old file is only there for reference.
- What worked: Line In level 50, 48000 Hz, speakers on the front jack, and the two-streams setting on.
- Your data lives in `%LOCALAPPDATA%\KnobController\MixAmpA50`.

## Files

| File | What it is |
| --- | --- |
| `MixAmpApp.pyw` | The window, tray icon, popups and set-up guide |
| `mixamp_engine.py` | Measuring the dials and live volume control |
| `knob.ps1` | The USB dial |
| `Install.cmd`, `install.ps1` | The installer |
| `Uninstall.cmd` | Removes the app (keeps your data) |
| `mixamp.ico`, `mixamp.png` | The logo |
| `my-dial-measurements/` | My saved measurements and a backup the app can restore |

## Disclaimer

This is a hobby project. It isn't made by, or linked to, Astro or Logitech. Use it at your own risk.

Licence: MIT (see `LICENSE`).
