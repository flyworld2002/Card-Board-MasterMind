@echo off
rem Puts approved listings of the Release schedule live at their time.
rem Task Scheduler (CBMReleaseGoLive) runs this every 5 minutes; see importer\release_go_live.py.
cd /d C:\Users\Fei\Card-Board-Master\Card-Board-MasterMind
set PYTHONUTF8=1
python -u main.py --release-tick >> logs\release_go_live.log 2>&1
