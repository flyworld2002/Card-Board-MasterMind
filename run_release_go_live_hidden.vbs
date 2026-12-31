' Runs run_release_go_live.bat with no console window (Task Scheduler: CBMReleaseGoLive).
' Waits for it, so Task Scheduler cannot start a second copy meanwhile.
CreateObject("WScript.Shell").Run """C:\Users\Fei\Card-Board-Master\Card-Board-MasterMind\run_release_go_live.bat""", 0, True
