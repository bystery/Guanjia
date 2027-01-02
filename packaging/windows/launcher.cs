using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

internal static class Program
{
#if HELM_GUI
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int MessageBoxW(IntPtr hWnd, string text, string caption, uint type);

    private static void ShowError(string message)
    {
        MessageBoxW(IntPtr.Zero, message, "Helm", 0x10);
    }
#endif

    private static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg))
            return "\"\"";
        bool needsQuotes = false;
        foreach (char c in arg)
        {
            if (char.IsWhiteSpace(c) || c == '"')
            {
                needsQuotes = true;
                break;
            }
        }
        if (!needsQuotes)
            return arg;
        var sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0)
                {
                    sb.Append('\\', backslashes);
                    backslashes = 0;
                }
                sb.Append(c);
            }
        }
        if (backslashes > 0)
            sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static string FindInstallRoot(string exeDir)
    {
        if (File.Exists(Path.Combine(exeDir, "app", "bin", "launch_mcp.py")))
            return exeDir;
        DirectoryInfo parent = Directory.GetParent(exeDir);
        if (parent != null && File.Exists(Path.Combine(parent.FullName, "app", "bin", "launch_mcp.py")))
            return parent.FullName;
        return exeDir;
    }

    private static int Main(string[] args)
    {
        string exePath = Process.GetCurrentProcess().MainModule.FileName;
        string exeDir = Path.GetDirectoryName(exePath) ?? ".";
        string root = FindInstallRoot(exeDir);

#if HELM_GUI
        string pythonExe = Path.Combine(root, "python", "pythonw.exe");
        if (!File.Exists(pythonExe))
            pythonExe = Path.Combine(root, "python", "python.exe");
#else
        string pythonExe = Path.Combine(root, "python", "python.exe");
#endif
        string launcherPy = Path.Combine(root, "app", "bin", "launch_mcp.py");
        if (!File.Exists(pythonExe) || !File.Exists(launcherPy))
        {
            string msg = "Helm installation incomplete: missing python or launch_mcp.py under " + root;
#if HELM_GUI
            ShowError(msg);
#else
            Console.Error.WriteLine(msg);
#endif
            return 1;
        }

        var argv = new List<string> { "-X", "utf8", launcherPy };
#if DEFAULT_PANEL_START
        if (args.Length == 0)
            argv.Add("--panel-start");
#elif DEFAULT_FIRST_RUN
        if (args.Length == 0)
            argv.Add("--first-run");
#endif
        argv.AddRange(args);

        var psi = new ProcessStartInfo
        {
            FileName = pythonExe,
            Arguments = string.Join(" ", argv.ConvertAll(QuoteArg).ToArray()),
            UseShellExecute = false,
#if HELM_GUI
            CreateNoWindow = true,
            RedirectStandardError = true,
#endif
        };

        string bundledNode = Path.Combine(root, "node", "node.exe");
        if (File.Exists(bundledNode) && string.IsNullOrEmpty(Environment.GetEnvironmentVariable("GUANJIA_NODE")))
            psi.EnvironmentVariables["GUANJIA_NODE"] = bundledNode;

        using (var proc = Process.Start(psi))
        {
            if (proc == null)
                return 1;
#if HELM_GUI
            string stderr = proc.StandardError.ReadToEnd();
            proc.WaitForExit();
            if (proc.ExitCode != 0)
            {
                string detail = string.IsNullOrWhiteSpace(stderr)
                    ? ("Helm panel failed to start (exit " + proc.ExitCode + ").")
                    : stderr.Trim();
                if (detail.Length > 600)
                    detail = detail.Substring(detail.Length - 600);
                ShowError(detail);
            }
            return proc.ExitCode;
#else
            proc.WaitForExit();
            return proc.ExitCode;
#endif
        }
    }
}
