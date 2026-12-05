-- Studio.app 的源码。App 打开期间 Studio 在后台运行；退出 App（程序坞右键「退出」或 ⌘Q）就停掉 Studio。
-- 在项目根目录运行下面这行生成 Studio.app（App 要放在项目根目录，它按自己的位置找 studio/）：
--   osacompile -s -o Studio.app studio/Studio.applescript

on studioDir()
	set appPath to POSIX path of (path to me)
	set rootDir to do shell script "dirname " & quoted form of appPath
	return rootDir & "/studio/"
end studioDir

on run
	do shell script quoted form of (studioDir() & "start.sh") & " > /dev/null 2>&1 &"
end run

on reopen
	open location "http://localhost:8777"
end reopen

on quit
	try
		do shell script quoted form of (studioDir() & "stop.sh")
	end try
	continue quit
end quit
