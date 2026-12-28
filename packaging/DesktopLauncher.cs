// Windows GUI bootstrap. The application uses only its adjacent, isolated Python runtime.
using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;
class DesktopLauncher {
    [STAThread] static int Main() {
        try {
            string root = AppDomain.CurrentDomain.BaseDirectory;
            var start = new ProcessStartInfo(Path.Combine(root, @"runtime\pythonw.exe"), "-I -B -X utf8 desktop.py");
            start.WorkingDirectory = root;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            foreach (string key in new string[]{"PYTHONPATH","PYTHONHOME","QT_PLUGIN_PATH","QT_QPA_PLATFORM_PLUGIN_PATH","QT_QPA_PLATFORM"}) start.EnvironmentVariables.Remove(key);
            using(var app = Process.Start(start)) {
                app.WaitForExit();
                if(app.ExitCode!=0) throw new Exception("启动或运行异常，请用 run-desktop.cmd 查看具体原因。");
            }
            return 0;
        } catch(Exception e) {
            MessageBox.Show(e.Message, "CAXA 工程图纸助手", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
