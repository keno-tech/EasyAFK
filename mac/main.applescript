-- Opens the EasyAFK dashboard, starting the Docker VM and server if needed.
property dashboardURL : "http://127.0.0.1:8765/"

on run
	try
		set progress total steps to 2
		set progress completed steps to 0
		set progress description to "Starting EasyAFK…"
		set progress additional description to "Starting the Docker VM. This can take a minute."
		set swapNote to runStep("vm")
		set progress completed steps to 1
		set progress additional description to "Starting the dashboard."
		runStep("dashboard")
		set progress completed steps to 2
		open location dashboardURL
		if swapNote is not "" then display notification swapNote with title "EasyAFK"
	on error message number code
		if code is -128 then return
		activate
		display dialog message with title "EasyAFK could not start" buttons {"OK"} default button "OK" with icon stop
	end try
end run

on runStep(stepName)
	set resources to POSIX path of (path to me) & "Contents/Resources/"
	set repo to do shell script "cat " & quoted form of (resources & "repo-path")
	-- Starting the VM can outlast the default two-minute reply limit.
	with timeout of 900 seconds
		return do shell script quoted form of (resources & "start.sh") & " " & stepName & " " & quoted form of repo
	end timeout
end runStep
