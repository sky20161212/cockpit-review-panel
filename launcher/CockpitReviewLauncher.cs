using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class CockpitReviewLauncher
{
    private const string ApplicationName = "CockpitReviewPanel";
    private const string EntryPoint = "cockpit-review-panel.py";

    // Only the documented GUI and offline modes are exposed by the release EXE.
    private static string[] Command(string[] args)
    {
        if (args.Length == 0) return new[] { "serve" };
        if (args.Length == 1 && args[0] == "--allow-write") return new[] { "serve", "--allow-write" };
        if (args.Length == 1 && args[0] == "--tag-emails") return new[] { "serve", "--tag-emails" };
        if (args.Length == 2 && ((args[0] == "--tag-emails" && args[1] == "--allow-write")
            || (args[0] == "--allow-write" && args[1] == "--tag-emails")))
            return new[] { "serve", "--tag-emails", "--allow-write" };
        if (args.Length == 1 && args[0] == "--self-test") return new[] { "self-test" };
        if (args.Length == 1 && args[0] == "--demo") return new[] { "demo" };
        if (args.Length == 3 && args[0] == "--demo" && args[1] == "--output" && args[2].Length > 0)
            return new[] { "demo", "--output", Path.GetFullPath(args[2]) };
        throw new ArgumentException("支持的参数为 --tag-emails、--allow-write、--demo [--output 文件]、--self-test。");
    }

    [STAThread]
    private static int Main(string[] args)
    {
        // Framework csc targets legacy defaults. Opt into the 4.6.2+ Windows path APIs
        // before touching the versioned cache (long user profiles can exceed MAX_PATH).
        AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
        AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
        bool interactive = args.Length == 0 || Array.IndexOf(args, "--tag-emails") >= 0
            || (args.Length == 1 && (args[0] == "--demo" || args[0] == "--allow-write"));
        try
        {
            string[] command = Command(args);
            string cache = EnsurePayload();
            string interpreter = interactive ? "pythonw.exe" : "python.exe";
            var info = new ProcessStartInfo
            {
                FileName = Path.Combine(cache, "runtime", interpreter),
                Arguments = "-X utf8 -B " + Quote(Path.Combine(cache, EntryPoint)) + " " +
                    String.Join(" ", Array.ConvertAll(command, Quote)),
                WorkingDirectory = cache,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            info.EnvironmentVariables["COCKPIT_REVIEW_LAUNCHER"] = typeof(CockpitReviewLauncher).Assembly.Location;
            info.EnvironmentVariables.Remove("COCKPIT_REVIEW_ALLOW_WRITE");
            using (var process = Process.Start(info))
            {
                process.WaitForExit();
                return process.ExitCode;
            }
        }
        catch (Exception error)
        {
            using (var diagnostic = new StreamWriter(Console.OpenStandardError(), new UTF8Encoding(false)))
                diagnostic.WriteLine(error.Message);
            if (interactive)
                MessageBox.Show(error.Message, "Cockpit 账号评估", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static string Hash(Stream source)
    {
        using (var sha = SHA256.Create())
            return BitConverter.ToString(sha.ComputeHash(source)).Replace("-", "").ToLowerInvariant();
    }

    private static void CheckDirectory(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("缓存目录包含重解析点，请选择本机普通目录。");
    }

    // The manifest lives inside the verified resource. The cache contains only its listed files.
    private static Dictionary<string, string> ReadManifest(ZipArchive archive)
    {
        var result = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        using (var reader = new StreamReader(archive.GetEntry("MANIFEST.sha256").Open(), Encoding.UTF8, true))
        {
            string line;
            while ((line = reader.ReadLine()) != null)
            {
                string relative = line.Substring(66).Replace('/', Path.DirectorySeparatorChar);
                if (line.Substring(64, 2) != "  " || Path.IsPathRooted(relative) || relative.Contains(":"))
                    throw new InvalidDataException("内嵌清单格式错误。");
                foreach (string part in relative.Split(Path.DirectorySeparatorChar))
                    if (part == "" || part == "." || part == "..") throw new InvalidDataException("内嵌清单路径错误。");
                result.Add(relative, line.Substring(0, 64));
            }
        }
        if (archive.Entries.Count != result.Count + 1 || !result.ContainsKey(EntryPoint) ||
            !result.ContainsKey(@"runtime\python.exe") || !result.ContainsKey(@"runtime\pythonw.exe"))
            throw new InvalidDataException("内嵌文件清单不完整。");
        return result;
    }

    private static bool Verify(string root, Dictionary<string, string> expected)
    {
        if (!Directory.Exists(root)) return false;
        var pending = new Stack<string>();
        pending.Push(root);
        int count = 0;
        while (pending.Count > 0)
        {
            string dir = pending.Pop();
            CheckDirectory(dir);
            foreach (string item in Directory.EnumerateFileSystemEntries(dir))
            {
                FileAttributes attributes = File.GetAttributes(item);
                if ((attributes & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("缓存中存在重解析点，请关闭面板并移除受影响的缓存目录。");
                string relative = item.Substring(root.Length + 1);
                if ((attributes & FileAttributes.Directory) != 0)
                {
                    // An added import directory (even if empty) can affect Python imports.
                    if (!ContainsDirectory(expected, relative)) return false;
                    pending.Push(item);
                    continue;
                }
                string digest;
                if (!expected.TryGetValue(relative, out digest)) return false;
                using (var stream = File.OpenRead(item))
                    if (Hash(stream) != digest) return false;
                count++;
            }
        }
        return count == expected.Count;
    }

    private static bool ContainsDirectory(Dictionary<string, string> expected, string relative)
    {
        string prefix = relative + Path.DirectorySeparatorChar;
        foreach (string file in expected.Keys)
            if (file.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    private static string EnsurePayload()
    {
        string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (String.IsNullOrWhiteSpace(local) || !Path.IsPathRooted(local))
            throw new IOException("缺少本地应用数据目录。");
        string appPath = Path.Combine(Path.GetFullPath(local), ApplicationName);
        string pythonRoot = Path.Combine(appPath, "runtime", PayloadIdentity.Sha256);
        // Use extended-length paths for all .NET file operations; the embedded
        // Python process receives the standard absolute path for its working directory.
        string app = appPath.StartsWith(@"\\", StringComparison.Ordinal)
            ? @"\\?\UNC\" + appPath.Substring(2) : @"\\?\" + appPath;
        string root = Path.Combine(app, "runtime");
        Directory.CreateDirectory(app);
        CheckDirectory(app);
        Directory.CreateDirectory(root);
        CheckDirectory(root);
        string destination = Path.Combine(root, PayloadIdentity.Sha256);
        using (var gate = new Mutex(false, @"Local\CockpitReviewPanel-" + PayloadIdentity.Sha256))
        {
            try { gate.WaitOne(); } catch (AbandonedMutexException) { /* A previous extraction was interrupted. */ }
            try
            {
                using (Stream resource = typeof(CockpitReviewLauncher).Assembly.GetManifestResourceStream("portable.zip"))
                {
                    if (resource == null || Hash(resource) != PayloadIdentity.Sha256)
                        throw new InvalidDataException("EXE 内嵌数据校验失败。");
                    resource.Position = 0;
                    using (var archive = new ZipArchive(resource, ZipArchiveMode.Read))
                    {
                        var manifest = ReadManifest(archive);
                        if (Verify(destination, manifest)) return pythonRoot;
                        string temporary = Path.Combine(root, ".extract-" + Guid.NewGuid().ToString("N"));
                        Directory.CreateDirectory(temporary);
                        try
                        {
                            foreach (string file in manifest.Keys)
                            {
                                string target = Path.Combine(temporary, file);
                                Directory.CreateDirectory(Path.GetDirectoryName(target));
                                archive.GetEntry(file.Replace(Path.DirectorySeparatorChar, '/')).ExtractToFile(target);
                            }
                            if (!Verify(temporary, manifest)) throw new InvalidDataException("运行时解压校验失败。");
                            // Preserve the old directory for inspection and avoid traversing untrusted files.
                            if (Directory.Exists(destination))
                                Directory.Move(destination, destination + ".invalid-" + Guid.NewGuid().ToString("N"));
                            Directory.Move(temporary, destination);
                        }
                        finally { if (Directory.Exists(temporary)) Directory.Delete(temporary, true); }
                    }
                }
            }
            finally { gate.ReleaseMutex(); }
        }
        return pythonRoot;
    }

    // Windows CRT quoting: double backslashes only before a quote or the closing delimiter.
    private static string Quote(string value)
    {
        var result = new StringBuilder("\"");
        int backslashes = 0;
        foreach (char item in value)
        {
            if (item == '\\') { backslashes++; continue; }
            if (item == '"') result.Append('\\', 2 * backslashes + 1);
            else result.Append('\\', backslashes);
            result.Append(item);
            backslashes = 0;
        }
        return result.Append('\\', 2 * backslashes).Append('"').ToString();
    }
}
