# Sample footage

Local-only folder for real BMW Drive Recorder footage and probe output.
Everything here except this README is ignored by git.

Suggested layout:

```
sample-footage/
  raw/        files copied from the car's drive, original names kept
              (e.g. 2026-10-07_08-27-18_Manual_Camera_Left.mp4)
  probe/      bmw_probe.py session folders copied off the Pi
  composed/   composites built locally for comparison
```

Handy commands from the repo root:

```
run/bmwcam.py scan sample-footage/raw
run/bmwcam.py inspect -v sample-footage/raw/*.mp4
run/bmwcam.py compose sample-footage/raw -o sample-footage/composed
run/bmw_probe.py analyze sample-footage/probe/<session>
```
