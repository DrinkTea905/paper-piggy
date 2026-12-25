// PaperPiggy Browser Router (piggy_router.exe)
// Ultra-fast zero-console Windows GUI subsystem link router.
// Compiled with Windows built-in .NET Framework 4.x csc.exe using ONLY mscorlib.dll
// and direct Win32 P/Invoke (no extra .NET assemblies, no console window, ~15-25ms startup).

using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32;

namespace PaperPiggyRouter
{
    internal static class Native
    {
        public const int ASFW_ANY = -1;
        public const int SW_SHOW = 5;
        public const int SW_RESTORE = 9;
        public const uint SWP_NOSIZE = 0x0001;
        public const uint SWP_NOMOVE = 0x0002;
        public const uint SWP_SHOWWINDOW = 0x0040;
        public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
        public static readonly IntPtr HWND_NOTOPMOST = new IntPtr(-2);

        public const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;
        public const uint TH32CS_SNAPPROCESS = 0x00000002;
        public const uint FILE_ATTRIBUTE_DIRECTORY = 0x0010;
        public const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x0400;
        public const uint INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF;
        public const int ProcessBasicInformation = 0;
        public const int ProcessCommandLineInformation = 60;

        public const uint WINHTTP_ACCESS_TYPE_NO_PROXY = 1;
        public const uint WINHTTP_QUERY_STATUS_CODE = 19;
        public const uint WINHTTP_QUERY_FLAG_NUMBER = 0x20000000;

        public const int AF_INET = 2;
        public const int TCP_TABLE_OWNER_PID_LISTENER = 3;
        public const int TCP_TABLE_OWNER_PID_ALL = 5;

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct STARTUPINFO
        {
            public int cb;
            public string lpReserved;
            public string lpDesktop;
            public string lpTitle;
            public int dwX;
            public int dwY;
            public int dwXSize;
            public int dwYSize;
            public int dwXCountChars;
            public int dwYCountChars;
            public int dwFillAttribute;
            public int dwFlags;
            public short wShowWindow;
            public short cbReserved2;
            public IntPtr lpReserved2;
            public IntPtr hStdInput;
            public IntPtr hStdOutput;
            public IntPtr hStdError;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct PROCESS_INFORMATION
        {
            public IntPtr hProcess;
            public IntPtr hThread;
            public uint dwProcessId;
            public uint dwThreadId;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct PROCESS_BASIC_INFORMATION
        {
            public IntPtr Reserved1;
            public IntPtr PebBaseAddress;
            public IntPtr Reserved2_0;
            public IntPtr Reserved2_1;
            public IntPtr UniqueProcessId;
            public IntPtr InheritedFromUniqueProcessId;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct UNICODE_STRING
        {
            public ushort Length;
            public ushort MaximumLength;
            public IntPtr Buffer;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct PROCESSENTRY32W
        {
            public uint dwSize;
            public uint cntUsage;
            public uint th32ProcessID;
            public IntPtr th32DefaultHeapID;
            public uint th32ModuleID;
            public uint cntThreads;
            public uint th32ParentProcessID;
            public int pcPriClassBase;
            public uint dwFlags;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]
            public string szExeFile;
        }

        public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool AllowSetForegroundWindow(int dwProcessId);

        [DllImport("user32.dll")]
        public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetClassNameW(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [DllImport("user32.dll")]
        public static extern bool BringWindowToTop(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool SetWindowPos(
            IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

        [DllImport("user32.dll")]
        public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool CreateProcessW(
            string lpApplicationName,
            StringBuilder lpCommandLine,
            IntPtr lpProcessAttributes,
            IntPtr lpThreadAttributes,
            bool bInheritHandles,
            uint dwCreationFlags,
            IntPtr lpEnvironment,
            string lpCurrentDirectory,
            ref STARTUPINFO lpStartupInfo,
            out PROCESS_INFORMATION lpProcessInformation);

        [DllImport("kernel32.dll")]
        public static extern bool CloseHandle(IntPtr hObject);

        [DllImport("kernel32.dll")]
        public static extern IntPtr GetCurrentProcess();

        [DllImport("kernel32.dll")]
        public static extern uint GetCurrentThreadId();

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern IntPtr OpenProcess(uint dwDesiredAccess, bool bInheritHandle, uint dwProcessId);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool QueryFullProcessImageNameW(
            IntPtr hProcess, uint dwFlags, StringBuilder lpExeName, ref uint lpdwSize);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint GetModuleFileNameW(IntPtr hModule, StringBuilder lpFilename, uint nSize);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint GetFullPathNameW(
            string lpFileName, uint nBufferLength, StringBuilder lpBuffer, IntPtr lpFilePart);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint GetFileAttributesW(string lpFileName);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern IntPtr CreateToolhelp32Snapshot(uint dwFlags, uint th32ProcessID);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool Process32FirstW(IntPtr hSnapshot, ref PROCESSENTRY32W lppe);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool Process32NextW(IntPtr hSnapshot, ref PROCESSENTRY32W lppe);

        [DllImport("kernel32.dll")]
        public static extern IntPtr LocalFree(IntPtr hMem);

        [DllImport("ntdll.dll")]
        public static extern int NtQueryInformationProcess(
            IntPtr processHandle,
            int processInformationClass,
            IntPtr processInformation,
            uint processInformationLength,
            out uint returnLength);

        [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr CommandLineToArgvW(string lpCmdLine, out int pNumArgs);

        [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr ShellExecuteW(
            IntPtr hwnd,
            string lpOperation,
            string lpFile,
            string lpParameters,
            string lpDirectory,
            int nShowCmd);

        [DllImport("iphlpapi.dll")]
        public static extern uint GetExtendedTcpTable(
            IntPtr pTcpTable,
            ref uint pdwSize,
            bool bOrder,
            int ulAf,
            int tableClass,
            uint reserved);

        [DllImport("winhttp.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr WinHttpOpen(
            string pszAgentW, uint dwAccessType, string pszProxyW, string pszProxyBypassW, uint dwFlags);

        [DllImport("winhttp.dll", SetLastError = true)]
        public static extern bool WinHttpSetTimeouts(
            IntPtr hInternet, int nResolveTimeout, int nConnectTimeout, int nSendTimeout, int nReceiveTimeout);

        [DllImport("winhttp.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr WinHttpConnect(
            IntPtr hSession, string pswzServerName, ushort nServerPort, uint dwReserved);

        [DllImport("winhttp.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr WinHttpOpenRequest(
            IntPtr hConnect,
            string pwszVerb,
            string pwszObjectName,
            string pwszVersion,
            string pwszReferrer,
            IntPtr ppwszAcceptTypes,
            uint dwFlags);

        [DllImport("winhttp.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool WinHttpSendRequest(
            IntPtr hRequest,
            string lpszHeaders,
            int dwHeadersLength,
            IntPtr lpOptional,
            uint dwOptionalLength,
            uint dwTotalLength,
            IntPtr dwContext);

        [DllImport("winhttp.dll", SetLastError = true)]
        public static extern bool WinHttpReceiveResponse(IntPtr hRequest, IntPtr lpReserved);

        [DllImport("winhttp.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool WinHttpQueryHeaders(
            IntPtr hRequest,
            uint dwInfoLevel,
            string pwszName,
            ref uint lpBuffer,
            ref uint lpdwBufferLength,
            IntPtr lpdwIndex);

        [DllImport("winhttp.dll", SetLastError = true)]
        public static extern bool WinHttpQueryDataAvailable(IntPtr hRequest, out uint lpdwNumberOfBytesAvailable);

        [DllImport("winhttp.dll", SetLastError = true)]
        public static extern bool WinHttpReadData(
            IntPtr hRequest, byte[] lpBuffer, uint dwNumberOfBytesToRead, out uint lpdwNumberOfBytesRead);

        [DllImport("winhttp.dll", SetLastError = true)]
        public static extern bool WinHttpCloseHandle(IntPtr hInternet);
    }

    internal sealed class MiniJson
    {
        private readonly string _s;
        private int _pos;

        private MiniJson(string s)
        {
            _s = s ?? string.Empty;
            _pos = 0;
        }

        public static object Parse(string json)
        {
            if (string.IsNullOrEmpty(json)) return null;
            var p = new MiniJson(json);
            p.SkipWs();
            if (p._pos >= p._s.Length) return null;
            return p.ParseValue();
        }

        private void SkipWs()
        {
            while (_pos < _s.Length)
            {
                char c = _s[_pos];
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n' || c == '\uFEFF')
                    _pos++;
                else
                    break;
            }
        }

        private object ParseValue()
        {
            SkipWs();
            if (_pos >= _s.Length) return null;
            char c = _s[_pos];
            if (c == '{') return ParseObject();
            if (c == '[') return ParseArray();
            if (c == '"') return ParseString();
            if (c == 't' && MatchLiteral("true")) return true;
            if (c == 'f' && MatchLiteral("false")) return false;
            if (c == 'n' && MatchLiteral("null")) return null;
            if (c == '-' || (c >= '0' && c <= '9')) return ParseNumber();
            return null;
        }

        private bool MatchLiteral(string lit)
        {
            if (_pos + lit.Length > _s.Length) return false;
            for (int i = 0; i < lit.Length; i++)
            {
                if (_s[_pos + i] != lit[i]) return false;
            }
            _pos += lit.Length;
            return true;
        }

        private Dictionary<string, object> ParseObject()
        {
            var dict = new Dictionary<string, object>(StringComparer.Ordinal);
            _pos++; // '{'
            SkipWs();
            if (_pos < _s.Length && _s[_pos] == '}')
            {
                _pos++;
                return dict;
            }
            while (_pos < _s.Length)
            {
                SkipWs();
                if (_pos >= _s.Length || _s[_pos] != '"') break;
                string key = ParseString();
                SkipWs();
                if (_pos >= _s.Length || _s[_pos] != ':') break;
                _pos++;
                object val = ParseValue();
                dict[key] = val;
                SkipWs();
                if (_pos < _s.Length && _s[_pos] == ',')
                {
                    _pos++;
                    continue;
                }
                if (_pos < _s.Length && _s[_pos] == '}')
                {
                    _pos++;
                    break;
                }
                break;
            }
            return dict;
        }

        private List<object> ParseArray()
        {
            var list = new List<object>();
            _pos++; // '['
            SkipWs();
            if (_pos < _s.Length && _s[_pos] == ']')
            {
                _pos++;
                return list;
            }
            while (_pos < _s.Length)
            {
                object val = ParseValue();
                list.Add(val);
                SkipWs();
                if (_pos < _s.Length && _s[_pos] == ',')
                {
                    _pos++;
                    continue;
                }
                if (_pos < _s.Length && _s[_pos] == ']')
                {
                    _pos++;
                    break;
                }
                break;
            }
            return list;
        }

        private string ParseString()
        {
            if (_pos >= _s.Length || _s[_pos] != '"') return string.Empty;
            _pos++;
            var sb = new StringBuilder();
            while (_pos < _s.Length)
            {
                char c = _s[_pos++];
                if (c == '"') return sb.ToString();
                if (c == '\\' && _pos < _s.Length)
                {
                    char esc = _s[_pos++];
                    switch (esc)
                    {
                        case '"': sb.Append('"'); break;
                        case '\\': sb.Append('\\'); break;
                        case '/': sb.Append('/'); break;
                        case 'b': sb.Append('\b'); break;
                        case 'f': sb.Append('\f'); break;
                        case 'n': sb.Append('\n'); break;
                        case 'r': sb.Append('\r'); break;
                        case 't': sb.Append('\t'); break;
                        case 'u':
                            if (_pos + 4 <= _s.Length)
                            {
                                string hex = _s.Substring(_pos, 4);
                                int code;
                                if (int.TryParse(hex, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out code))
                                    sb.Append((char)code);
                                _pos += 4;
                            }
                            break;
                        default:
                            sb.Append(esc);
                            break;
                    }
                }
                else
                {
                    sb.Append(c);
                }
            }
            return sb.ToString();
        }

        private object ParseNumber()
        {
            int start = _pos;
            if (_s[_pos] == '-') _pos++;
            bool isFloat = false;
            while (_pos < _s.Length)
            {
                char c = _s[_pos];
                if (c >= '0' && c <= '9') { _pos++; continue; }
                if (c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-')
                {
                    isFloat = true;
                    _pos++;
                    continue;
                }
                break;
            }
            string raw = _s.Substring(start, _pos - start);
            if (!isFloat)
            {
                long lv;
                if (long.TryParse(raw, NumberStyles.Integer, CultureInfo.InvariantCulture, out lv))
                    return lv;
            }
            double dv;
            if (double.TryParse(raw, NumberStyles.Float, CultureInfo.InvariantCulture, out dv))
                return dv;
            return 0L;
        }

        public static string Escape(string s)
        {
            if (s == null) return "null";
            var sb = new StringBuilder(s.Length + 2);
            sb.Append('"');
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                switch (c)
                {
                    case '"': sb.Append("\\\""); break;
                    case '\\': sb.Append("\\\\"); break;
                    case '\b': sb.Append("\\b"); break;
                    case '\f': sb.Append("\\f"); break;
                    case '\n': sb.Append("\\n"); break;
                    case '\r': sb.Append("\\r"); break;
                    case '\t': sb.Append("\\t"); break;
                    default:
                        if (c < 0x20)
                            sb.AppendFormat(CultureInfo.InvariantCulture, "\\u{0:x4}", (int)c);
                        else
                            sb.Append(c);
                        break;
                }
            }
            sb.Append('"');
            return sb.ToString();
        }
    }

    internal sealed class ParsedUrl
    {
        public string Raw;
        public string Scheme;
        public string Host;
        public int Port;
        public string Path;
        public string Query;
    }

    internal sealed class RuleItem
    {
        public string Type;  // "domain" or "process"
        public string Value;
        public bool Enabled;
    }

    internal sealed class RouterConfig
    {
        public bool Enabled = true;
        public int ServerPort = 8770;
        public string FallbackCommand = string.Empty;
        public string DedicatedBrowserConfig = string.Empty;
        public List<RuleItem> Rules = new List<RuleItem>();
        public string LoadedFrom = string.Empty;
    }

    internal sealed class DedicatedBrowserConfig
    {
        public string Executable = string.Empty;
        public string UserDataDir = string.Empty;
        public int Port = 0;
    }

    internal sealed class ProcessInfoRow
    {
        public uint Pid;
        public string Executable;
        public string Name;
        public string[] Args;
        public bool Unreadable;
    }

    internal static class Program
    {
        private static bool _dryRun = false;
        private static string _dryRunOut = null;
        private static string _parentOverride = null;

        [STAThread]
        private static int Main(string[] args)
        {
            try
            {
                return Run(args ?? new string[0]);
            }
            catch
            {
                return 1;
            }
        }

        private static int Run(string[] args)
        {
            string explicitConfig = null;
            string rawUrl = null;

            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i] ?? string.Empty;
                if (string.Equals(a, "--config", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    explicitConfig = args[++i];
                }
                else if (string.Equals(a, "--dry-run", StringComparison.OrdinalIgnoreCase))
                {
                    _dryRun = true;
                }
                else if (string.Equals(a, "--dry-run-out", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    _dryRunOut = args[++i];
                }
                else if (string.Equals(a, "--parent", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    _parentOverride = args[++i];
                }
                else if (rawUrl == null && !a.StartsWith("--", StringComparison.Ordinal))
                {
                    rawUrl = a;
                }
            }

            string configPath = ResolveConfigPath(explicitConfig);
            RouterConfig cfg = LoadRouterConfig(configPath);

            // Invoked without URL (e.g. directly from Start Menu): open fallback browser cleanly.
            if (string.IsNullOrEmpty(rawUrl))
            {
                return LaunchFallback(cfg, null, "no_url_fallback");
            }

            string trimmedUrl = rawUrl.Trim();
            if (HasControlChars(trimmedUrl) || trimmedUrl.Length > 16384)
            {
                WriteDryRun("rejected_invalid_url", trimmedUrl, string.Empty, "control_chars_or_too_long");
                return 2;
            }

            ParsedUrl parsed = ParseHttpUrl(trimmedUrl);
            if (parsed == null)
            {
                // Non-http(s) argument: still refuse ShellExecute; forward safely only if http/https.
                WriteDryRun("rejected_scheme", trimmedUrl, string.Empty, "unsupported_scheme");
                return 2;
            }

            // When disabled, bypass interception and forward straight to original default browser.
            if (!cfg.Enabled)
            {
                return LaunchFallback(cfg, trimmedUrl, "disabled_fallback");
            }

            bool isLocalPaperPiggy =
                string.Equals(parsed.Scheme, "http", StringComparison.OrdinalIgnoreCase)
                && IsLoopbackHost(parsed.Host)
                && parsed.Port == cfg.ServerPort;

            string normPath = (parsed.Path ?? "/").TrimEnd('/');
            if (normPath.Length == 0) normPath = "/";

            // Branch A: http://(127.0.0.1|localhost):<server_port>/browser/jump
            if (isLocalPaperPiggy && string.Equals(normPath, "/browser/jump", StringComparison.OrdinalIgnoreCase))
            {
                return HandleBrowserJump(cfg, parsed);
            }

            // Branch B: http://(127.0.0.1|localhost):<server_port>/jump
            if (isLocalPaperPiggy && string.Equals(normPath, "/jump", StringComparison.OrdinalIgnoreCase))
            {
                return HandleZoteroJump(cfg, parsed);
            }

            // Branch C: custom rules (domain whitelist or source process name)
            if (!isLocalPaperPiggy)
            {
                string matchedRule = MatchCustomRule(cfg, parsed);
                if (matchedRule != null)
                {
                    return HandleRuleToDedicatedBrowser(cfg, trimmedUrl, matchedRule);
                }
            }

            // Branch D: fallback to original default browser
            return LaunchFallback(cfg, trimmedUrl, "fallback");
        }

        private static int HandleBrowserJump(RouterConfig cfg, ParsedUrl parsed)
        {
            if (!_dryRun)
            {
                Native.AllowSetForegroundWindow(Native.ASFW_ANY);
            }

            string reqPath = BuildLocalJsonRequestPath("/browser/jump", parsed.Query);
            if (_dryRun)
            {
                string target = ExtractBrowserJumpTargetUrl(parsed.Query);
                WriteDryRun("branch_a_browser_jump", parsed.Raw,
                    "http://127.0.0.1:" + cfg.ServerPort.ToString(CultureInfo.InvariantCulture) + reqPath,
                    "target=" + (target ?? ""));
                return 0;
            }

            int statusCode;
            string body;
            bool httpOk = LocalHttpGet(cfg.ServerPort, reqPath, 1000, 2000, out statusCode, out body);
            if (httpOk && statusCode == 200)
            {
                var obj = MiniJson.Parse(body) as Dictionary<string, object>;
                if (obj != null)
                {
                    bool ok = GetBool(obj, "ok", false);
                    bool activated = GetBool(obj, "activated", false);
                    int pid = GetInt(obj, "pid", 0);
                    if (ok && activated)
                    {
                        return 0;
                    }
                    if (ok && pid > 0 && BringPidWindowToForeground((uint)pid))
                    {
                        return 0;
                    }
                }
            }

            // Fallback when PaperPiggy server is not running or activation returned false:
            // extract & validate target url, then direct CreateProcess to dedicated browser
            // while respecting port-conflict and isolated-profile boundaries.
            string targetUrl = ExtractBrowserJumpTargetUrl(parsed.Query);
            if (!ValidateDedicatedTargetUrl(targetUrl, cfg.ServerPort))
            {
                return 1;
            }
            return LaunchDedicatedBrowserDirect(cfg, targetUrl);
        }

        private static int HandleZoteroJump(RouterConfig cfg, ParsedUrl parsed)
        {
            if (!_dryRun)
            {
                Native.AllowSetForegroundWindow(Native.ASFW_ANY);
            }

            string reqPath = BuildLocalJsonRequestPath("/jump", parsed.Query);
            string zoteroFallback = BuildZoteroSelectFallbackUri(parsed.Query);
            if (_dryRun)
            {
                string detail = string.IsNullOrEmpty(zoteroFallback)
                    ? "zotero_silent"
                    : ("zotero_silent;fallback=" + zoteroFallback);
                WriteDryRun("branch_b_zotero_jump", parsed.Raw,
                    "http://127.0.0.1:" + cfg.ServerPort.ToString(CultureInfo.InvariantCulture) + reqPath,
                    detail);
                return 0;
            }

            int statusCode;
            string body;
            bool httpOk = LocalHttpGet(cfg.ServerPort, reqPath, 1000, 3000, out statusCode, out body);
            if (httpOk && statusCode == 200)
            {
                var obj = MiniJson.Parse(body) as Dictionary<string, object>;
                if (obj != null && GetBool(obj, "ok", false))
                {
                    return 0;
                }
            }

            // PaperPiggy local server is stopped/unreachable or jump failed:
            // degrade gracefully to direct zotero://select/library/items/<key> if possible,
            // and never fail silently with exit 0 when fallback cannot launch.
            if (!string.IsNullOrEmpty(zoteroFallback) && LaunchZoteroUri(zoteroFallback))
            {
                return 0;
            }
            return 1;
        }

        private static string ExtractQueryParam(string rawQuery, string paramName)
        {
            if (string.IsNullOrEmpty(rawQuery) || string.IsNullOrEmpty(paramName))
                return string.Empty;
            string[] parts = rawQuery.Split('&');
            for (int i = 0; i < parts.Length; i++)
            {
                string part = parts[i];
                if (string.IsNullOrEmpty(part)) continue;
                int eq = part.IndexOf('=');
                string k = eq >= 0 ? part.Substring(0, eq) : part;
                if (string.Equals(k, paramName, StringComparison.OrdinalIgnoreCase))
                {
                    string v = eq >= 0 ? part.Substring(eq + 1) : string.Empty;
                    return PercentDecode(v).Trim();
                }
            }
            return string.Empty;
        }

        private static bool IsZoteroItemKey(string key)
        {
            if (string.IsNullOrEmpty(key) || key.Length != 8)
                return false;
            for (int i = 0; i < key.Length; i++)
            {
                char c = key[i];
                bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9');
                if (!ok) return false;
            }
            return true;
        }

        private static string BuildZoteroSelectFallbackUri(string rawQuery)
        {
            string key = ExtractQueryParam(rawQuery, "key");
            if (!IsZoteroItemKey(key))
                return string.Empty;
            return "zotero://select/library/items/" + key.ToUpperInvariant();
        }

        private static bool HasRegisteredUriScheme(string scheme)
        {
            if (string.IsNullOrEmpty(scheme)) return false;
            try
            {
                using (RegistryKey hkcu = Registry.CurrentUser.OpenSubKey(
                    @"Software\Classes\" + scheme + @"\shell\open\command"))
                {
                    if (hkcu != null && !string.IsNullOrEmpty(hkcu.GetValue(null) as string))
                        return true;
                }
            }
            catch { }
            try
            {
                using (RegistryKey hkcr = Registry.ClassesRoot.OpenSubKey(scheme + @"\shell\open\command"))
                {
                    if (hkcr != null && !string.IsNullOrEmpty(hkcr.GetValue(null) as string))
                        return true;
                }
            }
            catch { }
            return false;
        }

        private static bool LaunchZoteroUri(string zoteroUri)
        {
            if (string.IsNullOrEmpty(zoteroUri)
                || HasControlChars(zoteroUri)
                || !zoteroUri.StartsWith("zotero://select/library/items/", StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            if (!HasRegisteredUriScheme("zotero"))
            {
                return false;
            }
            Native.AllowSetForegroundWindow(Native.ASFW_ANY);
            IntPtr res = Native.ShellExecuteW(IntPtr.Zero, "open", zoteroUri, null, null, Native.SW_SHOW);
            return res.ToInt64() > 32;
        }

        private static int HandleRuleToDedicatedBrowser(RouterConfig cfg, string targetUrl, string matchedRule)
        {
            if (!ValidateDedicatedTargetUrl(targetUrl, cfg.ServerPort))
            {
                return LaunchFallback(cfg, targetUrl, "rule_invalid_target_fallback");
            }

            string reqPath = "/browser/jump?url=" + PercentEncode(targetUrl) + "&reuse=1&json=1";
            if (_dryRun)
            {
                WriteDryRun("branch_c_rule_dedicated", targetUrl,
                    "http://127.0.0.1:" + cfg.ServerPort.ToString(CultureInfo.InvariantCulture) + reqPath,
                    matchedRule);
                return 0;
            }

            Native.AllowSetForegroundWindow(Native.ASFW_ANY);
            int statusCode;
            string body;
            bool httpOk = LocalHttpGet(cfg.ServerPort, reqPath, 1000, 2000, out statusCode, out body);
            if (httpOk && statusCode == 200)
            {
                var obj = MiniJson.Parse(body) as Dictionary<string, object>;
                if (obj != null)
                {
                    bool ok = GetBool(obj, "ok", false);
                    bool activated = GetBool(obj, "activated", false);
                    int pid = GetInt(obj, "pid", 0);
                    if (ok && activated)
                    {
                        return 0;
                    }
                    if (ok && pid > 0 && BringPidWindowToForeground((uint)pid))
                    {
                        return 0;
                    }
                }
            }

            return LaunchDedicatedBrowserDirect(cfg, targetUrl);
        }

        private static int LaunchDedicatedBrowserDirect(RouterConfig cfg, string targetUrl)
        {
            DedicatedBrowserConfig db = LoadDedicatedBrowserConfig(cfg);
            if (db == null)
            {
                return 1;
            }

            // Safety checks matching dedicated_browser.py boundaries.
            string exeName = Path.GetFileName(db.Executable ?? string.Empty);
            if (!Path.IsPathRooted(db.Executable) || !File.Exists(db.Executable)
                || (!string.Equals(exeName, "chrome.exe", StringComparison.OrdinalIgnoreCase)
                    && !string.Equals(exeName, "msedge.exe", StringComparison.OrdinalIgnoreCase))
                || IsSelfExecutable(db.Executable))
            {
                return 1;
            }

            if (db.Port < 1 || db.Port > 65535)
            {
                return 1;
            }

            if (!IsSafeExistingDedicatedProfileDir(db.UserDataDir))
            {
                return 1;
            }

            // Verify TCP port ownership and profile exclusivity before launching.
            Dictionary<uint, bool> owners = GetIpv4ListenerPids(db.Port);
            if (owners == null)
            {
                return 1;
            }
            if (owners.Count > 1)
            {
                // Ambiguous port ownership -> refuse to touch.
                return 1;
            }
            if (owners.Count == 1)
            {
                uint ownerPid = 0;
                foreach (uint p in owners.Keys) { ownerPid = p; break; }
                ProcessInfoRow row = QueryProcessInfo(ownerPid);
                if (!MatchesDedicatedBrowser(row, db))
                {
                    // Port occupied by another program or different profile -> refuse to launch/hijack.
                    return 1;
                }
                Native.AllowSetForegroundWindow((int)ownerPid);
            }
            else
            {
                // Port not open: ensure profile is not already held by a non-debugging browser instance.
                if (IsProfileInUseOrUnreadable(db))
                {
                    return 1;
                }
            }

            string safeUrl = SanitizeUrlForArg(targetUrl);
            var cmd = new StringBuilder();
            cmd.Append('"').Append(db.Executable).Append('"');
            cmd.Append(" --user-data-dir=\"").Append(db.UserDataDir).Append('"');
            cmd.Append(" --remote-debugging-port=").Append(db.Port.ToString(CultureInfo.InvariantCulture));
            cmd.Append(" --remote-debugging-address=127.0.0.1");
            cmd.Append(" --no-first-run --no-default-browser-check --restore-last-session");
            cmd.Append(" --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows");
            cmd.Append(" \"").Append(safeUrl).Append('"');

            Native.AllowSetForegroundWindow(Native.ASFW_ANY);
            return SpawnProcess(cmd.ToString()) ? 0 : 1;
        }

        private static int LaunchFallback(RouterConfig cfg, string targetUrl, string actionLabel)
        {
            string template = (cfg != null ? cfg.FallbackCommand : null) ?? string.Empty;
            template = template.Trim();
            if (template.Length == 0)
            {
                WriteDryRun("blocked_no_fallback", targetUrl ?? string.Empty, string.Empty, "empty_fallback_command");
                return 2;
            }

            if (IsFallbackSelfLoop(template))
            {
                WriteDryRun("blocked_self_loop", targetUrl ?? string.Empty, template, "fallback_points_to_self");
                return 2;
            }

            string cmdLine = BuildFallbackCommandLine(template, targetUrl);
            if (string.IsNullOrEmpty(cmdLine))
            {
                WriteDryRun("blocked_invalid_fallback", targetUrl ?? string.Empty, template, "invalid_command_line");
                return 2;
            }

            if (_dryRun)
            {
                WriteDryRun(actionLabel, targetUrl ?? string.Empty, cmdLine, "ok");
                return 0;
            }

            Native.AllowSetForegroundWindow(Native.ASFW_ANY);
            return SpawnProcess(cmdLine) ? 0 : 1;
        }

        private static bool SpawnProcess(string commandLine)
        {
            var si = new Native.STARTUPINFO();
            si.cb = Marshal.SizeOf(typeof(Native.STARTUPINFO));
            Native.PROCESS_INFORMATION pi;
            var mutableCmd = new StringBuilder(commandLine, commandLine.Length + 64);
            bool ok = Native.CreateProcessW(
                null,
                mutableCmd,
                IntPtr.Zero,
                IntPtr.Zero,
                false,
                0,
                IntPtr.Zero,
                null,
                ref si,
                out pi);
            if (ok)
            {
                if (pi.hThread != IntPtr.Zero) Native.CloseHandle(pi.hThread);
                if (pi.hProcess != IntPtr.Zero) Native.CloseHandle(pi.hProcess);
            }
            return ok;
        }

        private static bool BringPidWindowToForeground(uint pid)
        {
            var handles = new List<IntPtr>();
            Native.EnumWindows((hWnd, lParam) =>
            {
                uint owner;
                Native.GetWindowThreadProcessId(hWnd, out owner);
                if (owner == pid && Native.IsWindowVisible(hWnd))
                {
                    var cls = new StringBuilder(128);
                    Native.GetClassNameW(hWnd, cls, cls.Capacity);
                    if (cls.ToString().StartsWith("Chrome_WidgetWin_", StringComparison.Ordinal))
                    {
                        handles.Add(hWnd);
                    }
                }
                return true;
            }, IntPtr.Zero);

            if (handles.Count == 0) return false;
            IntPtr hwnd = handles[0];
            Native.ShowWindow(hwnd, Native.IsIconic(hwnd) ? Native.SW_RESTORE : Native.SW_SHOW);
            if (Native.SetForegroundWindow(hwnd) && Native.GetForegroundWindow() == hwnd)
                return true;

            IntPtr fg = Native.GetForegroundWindow();
            uint curTid = Native.GetCurrentThreadId();
            uint dummy;
            uint fgTid = fg != IntPtr.Zero ? Native.GetWindowThreadProcessId(fg, out dummy) : 0;
            uint targetTid = Native.GetWindowThreadProcessId(hwnd, out dummy);
            bool attFg = fgTid != 0 && fgTid != curTid && Native.AttachThreadInput(fgTid, curTid, true);
            bool attTarget = targetTid != 0 && targetTid != curTid && targetTid != fgTid
                && Native.AttachThreadInput(targetTid, curTid, true);
            try
            {
                uint flags = Native.SWP_NOMOVE | Native.SWP_NOSIZE | Native.SWP_SHOWWINDOW;
                Native.SetWindowPos(hwnd, Native.HWND_TOPMOST, 0, 0, 0, 0, flags);
                Native.SetWindowPos(hwnd, Native.HWND_NOTOPMOST, 0, 0, 0, 0, flags);
                Native.BringWindowToTop(hwnd);
                Native.SetForegroundWindow(hwnd);
            }
            finally
            {
                if (attTarget) Native.AttachThreadInput(targetTid, curTid, false);
                if (attFg) Native.AttachThreadInput(fgTid, curTid, false);
            }
            return Native.GetForegroundWindow() == hwnd;
        }

        private static bool LocalHttpGet(
            int port, string pathAndQuery, int connectMs, int recvMs, out int statusCode, out string body)
        {
            statusCode = 0;
            body = string.Empty;
            IntPtr hSession = IntPtr.Zero;
            IntPtr hConnect = IntPtr.Zero;
            IntPtr hRequest = IntPtr.Zero;
            try
            {
                hSession = Native.WinHttpOpen(
                    "PaperPiggyRouter/1.0",
                    Native.WINHTTP_ACCESS_TYPE_NO_PROXY,
                    null,
                    null,
                    0);
                if (hSession == IntPtr.Zero) return false;
                Native.WinHttpSetTimeouts(hSession, connectMs, connectMs, recvMs, recvMs);
                hConnect = Native.WinHttpConnect(hSession, "127.0.0.1", (ushort)port, 0);
                if (hConnect == IntPtr.Zero) return false;
                hRequest = Native.WinHttpOpenRequest(
                    hConnect, "GET", pathAndQuery, null, null, IntPtr.Zero, 0);
                if (hRequest == IntPtr.Zero) return false;
                if (!Native.WinHttpSendRequest(hRequest, null, 0, IntPtr.Zero, 0, 0, IntPtr.Zero))
                    return false;
                if (!Native.WinHttpReceiveResponse(hRequest, IntPtr.Zero))
                    return false;

                uint code = 0;
                uint size = sizeof(uint);
                if (Native.WinHttpQueryHeaders(
                    hRequest,
                    Native.WINHTTP_QUERY_STATUS_CODE | Native.WINHTTP_QUERY_FLAG_NUMBER,
                    null,
                    ref code,
                    ref size,
                    IntPtr.Zero))
                {
                    statusCode = (int)code;
                }

                var ms = new MemoryStream();
                byte[] buf = new byte[4096];
                int total = 0;
                while (total < 131072)
                {
                    uint avail;
                    if (!Native.WinHttpQueryDataAvailable(hRequest, out avail) || avail == 0)
                        break;
                    uint toRead = avail > (uint)buf.Length ? (uint)buf.Length : avail;
                    uint read;
                    if (!Native.WinHttpReadData(hRequest, buf, toRead, out read) || read == 0)
                        break;
                    ms.Write(buf, 0, (int)read);
                    total += (int)read;
                }
                body = Encoding.UTF8.GetString(ms.ToArray());
                return true;
            }
            catch
            {
                return false;
            }
            finally
            {
                if (hRequest != IntPtr.Zero) Native.WinHttpCloseHandle(hRequest);
                if (hConnect != IntPtr.Zero) Native.WinHttpCloseHandle(hConnect);
                if (hSession != IntPtr.Zero) Native.WinHttpCloseHandle(hSession);
            }
        }

        private static string ResolveConfigPath(string explicitConfig)
        {
            if (!string.IsNullOrEmpty(explicitConfig))
                return explicitConfig;

            string envData = Environment.GetEnvironmentVariable("LOCALKB_DATA");
            if (!string.IsNullOrEmpty(envData))
            {
                string cand = Path.Combine(envData, "browser_router.json");
                if (File.Exists(cand)) return cand;
            }

            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(
                    @"Software\Clients\StartMenuInternet\PaperPiggyRouter"))
                {
                    if (key != null)
                    {
                        string regPath = key.GetValue("ConfigPath") as string;
                        if (!string.IsNullOrEmpty(regPath) && File.Exists(regPath))
                            return regPath;
                    }
                }
            }
            catch { }

            string selfPath = GetSelfExecutablePath();
            if (!string.IsNullOrEmpty(selfPath))
            {
                string exeDir = Path.GetDirectoryName(selfPath) ?? string.Empty;
                // Bundle layout: <install>\app\bin\piggy_router.exe -> <install>\data\browser_router.json
                string bundleCand = Path.GetFullPath(Path.Combine(exeDir, @"..\..\data\browser_router.json"));
                if (File.Exists(bundleCand)) return bundleCand;
                // Dev layout: src\bin\piggy_router.exe -> src\data\browser_router.json
                string devCand = Path.GetFullPath(Path.Combine(exeDir, @"..\data\browser_router.json"));
                if (File.Exists(devCand)) return devCand;
            }

            string localAppData = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (!string.IsNullOrEmpty(localAppData))
            {
                string fallback = Path.Combine(localAppData, @"PaperPiggy\data\browser_router.json");
                if (File.Exists(fallback)) return fallback;
            }

            return string.Empty;
        }

        private static RouterConfig LoadRouterConfig(string path)
        {
            var cfg = new RouterConfig();
            if (string.IsNullOrEmpty(path) || !File.Exists(path))
                return cfg;

            cfg.LoadedFrom = path;
            try
            {
                string text = File.ReadAllText(path, Encoding.UTF8);
                var obj = MiniJson.Parse(text) as Dictionary<string, object>;
                if (obj == null) return cfg;

                cfg.Enabled = GetBool(obj, "enabled", true);
                int port = GetInt(obj, "server_port", 8770);
                cfg.ServerPort = (port >= 1 && port <= 65535) ? port : 8770;
                cfg.FallbackCommand = GetString(obj, "fallback_command", string.Empty);
                cfg.DedicatedBrowserConfig = GetString(obj, "dedicated_browser_config", string.Empty);

                object rulesObj;
                if (obj.TryGetValue("rules", out rulesObj))
                {
                    var list = rulesObj as List<object>;
                    if (list != null)
                    {
                        for (int i = 0; i < list.Count; i++)
                        {
                            object item = list[i];
                            string strItem = item as string;
                            if (strItem != null)
                            {
                                string v = strItem.Trim();
                                if (v.Length > 0)
                                    cfg.Rules.Add(new RuleItem { Type = "domain", Value = v, Enabled = true });
                                continue;
                            }
                            var dictItem = item as Dictionary<string, object>;
                            if (dictItem != null)
                            {
                                string rType = GetString(dictItem, "type", "domain").Trim().ToLowerInvariant();
                                string rVal = GetString(dictItem, "value", string.Empty).Trim();
                                bool rEn = GetBool(dictItem, "enabled", true);
                                if (rVal.Length > 0 && (rType == "domain" || rType == "process"))
                                {
                                    cfg.Rules.Add(new RuleItem { Type = rType, Value = rVal, Enabled = rEn });
                                }
                            }
                        }
                    }
                }
            }
            catch { }
            return cfg;
        }

        private static DedicatedBrowserConfig LoadDedicatedBrowserConfig(RouterConfig cfg)
        {
            string dbPath = cfg != null ? cfg.DedicatedBrowserConfig : string.Empty;
            if (string.IsNullOrEmpty(dbPath) && cfg != null && !string.IsNullOrEmpty(cfg.LoadedFrom))
            {
                string dir = Path.GetDirectoryName(cfg.LoadedFrom);
                if (!string.IsNullOrEmpty(dir))
                    dbPath = Path.Combine(dir, "dedicated_browser.json");
            }
            if (string.IsNullOrEmpty(dbPath) || !File.Exists(dbPath))
                return null;
            try
            {
                string text = File.ReadAllText(dbPath, Encoding.UTF8);
                var obj = MiniJson.Parse(text) as Dictionary<string, object>;
                if (obj == null) return null;
                return new DedicatedBrowserConfig
                {
                    Executable = GetString(obj, "executable", string.Empty),
                    UserDataDir = GetString(obj, "user_data_dir", string.Empty),
                    Port = GetInt(obj, "port", 0),
                };
            }
            catch
            {
                return null;
            }
        }

        private static string MatchCustomRule(RouterConfig cfg, ParsedUrl parsed)
        {
            if (cfg == null || cfg.Rules == null || cfg.Rules.Count == 0)
                return null;

            string host = (parsed.Host ?? string.Empty).Trim().ToLowerInvariant();
            string parentName = null;
            bool parentResolved = false;

            for (int i = 0; i < cfg.Rules.Count; i++)
            {
                RuleItem rule = cfg.Rules[i];
                if (rule == null || !rule.Enabled || string.IsNullOrEmpty(rule.Value))
                    continue;

                if (rule.Type == "domain")
                {
                    string dom = rule.Value.Trim().ToLowerInvariant();
                    while (dom.StartsWith("*.", StringComparison.Ordinal)) dom = dom.Substring(2);
                    dom = dom.TrimStart('.');
                    if (dom.Length == 0 || dom == "localhost" || dom == "127.0.0.1")
                        continue;
                    if (host == dom || host.EndsWith("." + dom, StringComparison.Ordinal))
                        return "domain:" + dom;
                }
                else if (rule.Type == "process")
                {
                    if (!parentResolved)
                    {
                        parentResolved = true;
                        parentName = !string.IsNullOrEmpty(_parentOverride)
                            ? _parentOverride.Trim().ToLowerInvariant()
                            : GetParentProcessBasename();
                    }
                    if (string.IsNullOrEmpty(parentName))
                        continue;
                    string want = rule.Value.Trim().ToLowerInvariant();
                    if (!want.EndsWith(".exe", StringComparison.Ordinal))
                        want += ".exe";
                    string actual = parentName.EndsWith(".exe", StringComparison.Ordinal)
                        ? parentName
                        : parentName + ".exe";
                    if (string.Equals(actual, want, StringComparison.OrdinalIgnoreCase))
                        return "process:" + want;
                }
            }
            return null;
        }

        private static string GetParentProcessBasename()
        {
            try
            {
                int size = Marshal.SizeOf(typeof(Native.PROCESS_BASIC_INFORMATION));
                IntPtr buf = Marshal.AllocHGlobal(size);
                try
                {
                    uint retLen;
                    int status = Native.NtQueryInformationProcess(
                        Native.GetCurrentProcess(), Native.ProcessBasicInformation, buf, (uint)size, out retLen);
                    if (status < 0) return null;
                    var pbi = (Native.PROCESS_BASIC_INFORMATION)Marshal.PtrToStructure(
                        buf, typeof(Native.PROCESS_BASIC_INFORMATION));
                    long ppidLong = pbi.InheritedFromUniqueProcessId.ToInt64();
                    if (ppidLong <= 0) return null;
                    string img = QueryProcessImagePath((uint)ppidLong);
                    if (string.IsNullOrEmpty(img)) return null;
                    return Path.GetFileName(img).ToLowerInvariant();
                }
                finally
                {
                    Marshal.FreeHGlobal(buf);
                }
            }
            catch
            {
                return null;
            }
        }

        private static string QueryProcessImagePath(uint pid)
        {
            IntPtr h = Native.OpenProcess(Native.PROCESS_QUERY_LIMITED_INFORMATION, false, pid);
            if (h == IntPtr.Zero) return null;
            try
            {
                uint cap = 32768;
                var sb = new StringBuilder((int)cap);
                if (!Native.QueryFullProcessImageNameW(h, 0, sb, ref cap))
                    return null;
                return sb.ToString();
            }
            finally
            {
                Native.CloseHandle(h);
            }
        }

        private static ProcessInfoRow QueryProcessInfo(uint pid)
        {
            IntPtr h = Native.OpenProcess(Native.PROCESS_QUERY_LIMITED_INFORMATION, false, pid);
            if (h == IntPtr.Zero) return null;
            try
            {
                uint cap = 32768;
                var img = new StringBuilder((int)cap);
                if (!Native.QueryFullProcessImageNameW(h, 0, img, ref cap))
                    return null;

                uint needed = 0;
                Native.NtQueryInformationProcess(
                    h, Native.ProcessCommandLineInformation, IntPtr.Zero, 0, out needed);
                if (needed == 0 || needed > 1048576)
                    return null;

                IntPtr buf = Marshal.AllocHGlobal((int)needed);
                try
                {
                    if (Native.NtQueryInformationProcess(
                        h, Native.ProcessCommandLineInformation, buf, needed, out needed) < 0)
                        return null;
                    var ustr = (Native.UNICODE_STRING)Marshal.PtrToStructure(buf, typeof(Native.UNICODE_STRING));
                    long start = buf.ToInt64();
                    long ptr = ustr.Buffer.ToInt64();
                    if (ptr == 0 || ptr < start || ptr + ustr.Length > start + needed)
                        return null;
                    string cmd = Marshal.PtrToStringUni(ustr.Buffer, ustr.Length / 2);
                    string[] args = SplitCommandLine(cmd);
                    return new ProcessInfoRow
                    {
                        Pid = pid,
                        Executable = img.ToString(),
                        Name = Path.GetFileName(img.ToString()),
                        Args = args,
                        Unreadable = false,
                    };
                }
                finally
                {
                    Marshal.FreeHGlobal(buf);
                }
            }
            finally
            {
                Native.CloseHandle(h);
            }
        }

        private static bool IsProfileInUseOrUnreadable(DedicatedBrowserConfig db)
        {
            string wantedProfile = NormalizePath(db.UserDataDir);
            string wantedExeName = Path.GetFileName(db.Executable ?? string.Empty);
            IntPtr snap = Native.CreateToolhelp32Snapshot(Native.TH32CS_SNAPPROCESS, 0);
            if (snap == IntPtr.Zero || snap == new IntPtr(-1))
                return true;
            try
            {
                var entry = new Native.PROCESSENTRY32W();
                entry.dwSize = (uint)Marshal.SizeOf(typeof(Native.PROCESSENTRY32W));
                bool ok = Native.Process32FirstW(snap, ref entry);
                while (ok)
                {
                    string name = entry.szExeFile ?? string.Empty;
                    if (string.Equals(name, "chrome.exe", StringComparison.OrdinalIgnoreCase)
                        || string.Equals(name, "msedge.exe", StringComparison.OrdinalIgnoreCase))
                    {
                        ProcessInfoRow row = QueryProcessInfo(entry.th32ProcessID);
                        if (row == null)
                        {
                            if (string.Equals(name, wantedExeName, StringComparison.OrdinalIgnoreCase))
                                return true;
                        }
                        else
                        {
                            string prof = ExtractFlag(row.Args, "--user-data-dir");
                            string ptype = ExtractFlag(row.Args, "--type");
                            if (!string.IsNullOrEmpty(prof) && string.IsNullOrEmpty(ptype)
                                && string.Equals(NormalizePath(prof), wantedProfile, StringComparison.OrdinalIgnoreCase))
                            {
                                return true;
                            }
                        }
                    }
                    ok = Native.Process32NextW(snap, ref entry);
                }
                return false;
            }
            finally
            {
                Native.CloseHandle(snap);
            }
        }

        private static bool MatchesDedicatedBrowser(ProcessInfoRow row, DedicatedBrowserConfig db)
        {
            if (row == null || row.Args == null) return false;
            if (!string.Equals(NormalizePath(row.Executable), NormalizePath(db.Executable), StringComparison.OrdinalIgnoreCase))
                return false;
            string rPort = ExtractFlag(row.Args, "--remote-debugging-port");
            if (!string.Equals(rPort, db.Port.ToString(CultureInfo.InvariantCulture), StringComparison.Ordinal))
                return false;
            string rProf = ExtractFlag(row.Args, "--user-data-dir");
            if (string.IsNullOrEmpty(rProf)
                || !string.Equals(NormalizePath(rProf), NormalizePath(db.UserDataDir), StringComparison.OrdinalIgnoreCase))
                return false;
            for (int i = 0; i < row.Args.Length; i++)
            {
                if ((row.Args[i] ?? string.Empty).StartsWith("--headless", StringComparison.OrdinalIgnoreCase))
                    return false;
            }
            return true;
        }

        private static string ExtractFlag(string[] args, string flagName)
        {
            if (args == null) return null;
            string prefix = flagName + "=";
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i] ?? string.Empty;
                if (a.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    return a.Substring(prefix.Length);
                if (string.Equals(a, flagName, StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                    return args[i + 1];
            }
            return null;
        }

        private static Dictionary<uint, bool> GetIpv4ListenerPids(int port)
        {
            uint size = 0;
            uint code = Native.GetExtendedTcpTable(
                IntPtr.Zero, ref size, false, Native.AF_INET, Native.TCP_TABLE_OWNER_PID_ALL, 0);
            if (code != 0 && code != 122) return null;
            IntPtr buf = Marshal.AllocHGlobal((int)size);
            try
            {
                if (Native.GetExtendedTcpTable(
                    buf, ref size, false, Native.AF_INET, Native.TCP_TABLE_OWNER_PID_ALL, 0) != 0)
                    return null;
                uint count = (uint)Marshal.ReadInt32(buf, 0);
                var owners = new Dictionary<uint, bool>();
                for (uint i = 0; i < count; i++)
                {
                    int off = 4 + (int)(i * 24);
                    uint state = (uint)Marshal.ReadInt32(buf, off);
                    uint localAddr = (uint)Marshal.ReadInt32(buf, off + 4);
                    uint localPortRaw = (uint)Marshal.ReadInt32(buf, off + 8);
                    uint pid = (uint)Marshal.ReadInt32(buf, off + 20);
                    int localPort = (int)(((localPortRaw & 0xFF) << 8) | ((localPortRaw >> 8) & 0xFF));
                    // state == 2 is MIB_TCP_STATE_LISTEN; 0x0100007F is 127.0.0.1 in network byte order, 0 is 0.0.0.0
                    if (state == 2 && localPort == port && (localAddr == 0 || localAddr == 0x0100007Fu))
                    {
                        owners[pid] = true;
                    }
                }
                return owners;
            }
            finally
            {
                Marshal.FreeHGlobal(buf);
            }
        }

        private static bool IsSafeExistingDedicatedProfileDir(string dir)
        {
            if (string.IsNullOrEmpty(dir) || !Path.IsPathRooted(dir)) return false;
            string norm = NormalizePath(dir);
            string localAppData = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (!string.IsNullOrEmpty(localAppData))
            {
                string[] dailyRoots = new string[]
                {
                    NormalizePath(Path.Combine(localAppData, @"Google\Chrome\User Data")),
                    NormalizePath(Path.Combine(localAppData, @"Microsoft\Edge\User Data")),
                };
                for (int i = 0; i < dailyRoots.Length; i++)
                {
                    string d = dailyRoots[i];
                    if (string.Equals(norm, d, StringComparison.OrdinalIgnoreCase)
                        || norm.StartsWith(d + "\\", StringComparison.OrdinalIgnoreCase))
                    {
                        return false;
                    }
                }
            }
            uint attrs = Native.GetFileAttributesW(dir);
            if (attrs == Native.INVALID_FILE_ATTRIBUTES) return false;
            if ((attrs & Native.FILE_ATTRIBUTE_REPARSE_POINT) != 0) return false;
            if ((attrs & Native.FILE_ATTRIBUTE_DIRECTORY) == 0) return false;
            return true;
        }

        private static bool IsFallbackSelfLoop(string template)
        {
            if (string.IsNullOrEmpty(template)) return true;
            if (template.IndexOf("PaperPiggyRouterURL", StringComparison.OrdinalIgnoreCase) >= 0)
                return true;
            string[] parts = SplitCommandLine(template);
            if (parts == null || parts.Length == 0 || string.IsNullOrEmpty(parts[0]))
                return true;
            return IsSelfExecutable(parts[0]);
        }

        private static bool IsSelfExecutable(string candidateExe)
        {
            if (string.IsNullOrEmpty(candidateExe)) return true;
            string fileName = Path.GetFileName(candidateExe.Trim('"'));
            if (string.Equals(fileName, "piggy_router.exe", StringComparison.OrdinalIgnoreCase))
                return true;
            string self = GetSelfExecutablePath();
            if (!string.IsNullOrEmpty(self))
            {
                if (string.Equals(NormalizePath(candidateExe), NormalizePath(self), StringComparison.OrdinalIgnoreCase))
                    return true;
            }
            return false;
        }

        private static string GetSelfExecutablePath()
        {
            var sb = new StringBuilder(32768);
            uint n = Native.GetModuleFileNameW(IntPtr.Zero, sb, (uint)sb.Capacity);
            return n > 0 ? sb.ToString() : string.Empty;
        }

        private static string NormalizePath(string p)
        {
            if (string.IsNullOrEmpty(p)) return string.Empty;
            string clean = p.Trim().Trim('"');
            var sb = new StringBuilder(32768);
            uint n = Native.GetFullPathNameW(clean, (uint)sb.Capacity, sb, IntPtr.Zero);
            string full = n > 0 ? sb.ToString() : clean;
            return full.TrimEnd('\\', '/').ToLowerInvariant();
        }

        private static string[] SplitCommandLine(string cmdLine)
        {
            if (string.IsNullOrEmpty(cmdLine)) return new string[0];
            int count;
            IntPtr argv = Native.CommandLineToArgvW(cmdLine, out count);
            if (argv == IntPtr.Zero) return new string[0];
            try
            {
                var result = new string[count];
                for (int i = 0; i < count; i++)
                {
                    IntPtr ptr = Marshal.ReadIntPtr(argv, i * IntPtr.Size);
                    result[i] = Marshal.PtrToStringUni(ptr) ?? string.Empty;
                }
                return result;
            }
            finally
            {
                Native.LocalFree(argv);
            }
        }

        private static string BuildFallbackCommandLine(string template, string targetUrl)
        {
            if (string.IsNullOrEmpty(targetUrl))
            {
                string noArg = template
                    .Replace("\"%1\"", "")
                    .Replace("\"%L\"", "")
                    .Replace("\"%l\"", "")
                    .Replace("%1", "")
                    .Replace("%L", "")
                    .Replace("%l", "")
                    .Trim();
                return noArg;
            }

            string safeUrl = SanitizeUrlForArg(targetUrl);
            string[] quotedTokens = new string[] { "\"%1\"", "\"%L\"", "\"%l\"" };
            for (int i = 0; i < quotedTokens.Length; i++)
            {
                int idx = template.IndexOf(quotedTokens[i], StringComparison.OrdinalIgnoreCase);
                if (idx >= 0)
                {
                    return template.Substring(0, idx) + "\"" + safeUrl + "\""
                        + template.Substring(idx + quotedTokens[i].Length);
                }
            }

            string[] bareTokens = new string[] { "%1", "%L", "%l" };
            bool hasSingleArg = template.IndexOf("--single-argument", StringComparison.OrdinalIgnoreCase) >= 0;
            for (int i = 0; i < bareTokens.Length; i++)
            {
                int idx = template.IndexOf(bareTokens[i], StringComparison.OrdinalIgnoreCase);
                if (idx >= 0)
                {
                    string repl = hasSingleArg ? safeUrl : ("\"" + safeUrl + "\"");
                    return template.Substring(0, idx) + repl
                        + template.Substring(idx + bareTokens[i].Length);
                }
            }

            return template + " \"" + safeUrl + "\"";
        }

        private static string SanitizeUrlForArg(string url)
        {
            if (string.IsNullOrEmpty(url)) return string.Empty;
            var sb = new StringBuilder(url.Length);
            for (int i = 0; i < url.Length; i++)
            {
                char c = url[i];
                if (c < 0x20) continue;
                if (c == '"') sb.Append("%22");
                else if (c == ' ') sb.Append("%20");
                else sb.Append(c);
            }
            return sb.ToString();
        }

        private static string BuildLocalJsonRequestPath(string basePath, string rawQuery)
        {
            if (string.IsNullOrEmpty(rawQuery))
                return basePath + "?json=1";
            if (ContainsJsonParam(rawQuery))
                return basePath + "?" + rawQuery;
            return basePath + "?" + rawQuery + "&json=1";
        }

        private static bool ContainsJsonParam(string q)
        {
            string lower = "&" + q.ToLowerInvariant() + "&";
            return lower.Contains("&json=1&");
        }

        private static string ExtractBrowserJumpTargetUrl(string rawQuery)
        {
            if (string.IsNullOrEmpty(rawQuery)) return string.Empty;
            string q = rawQuery;
            int idx = -1;
            if (q.StartsWith("url=", StringComparison.OrdinalIgnoreCase))
            {
                idx = 4;
            }
            else
            {
                int found = q.IndexOf("&url=", StringComparison.OrdinalIgnoreCase);
                if (found >= 0) idx = found + 5;
            }
            if (idx < 0) return string.Empty;

            string rawVal = q.Substring(idx);
            // Strip trailing router/jump control parameters (&reuse=0/1, &json=0/1) if present.
            rawVal = StripControlFlag(rawVal, "&reuse=1");
            rawVal = StripControlFlag(rawVal, "&reuse=0");
            rawVal = StripControlFlag(rawVal, "&json=1");
            rawVal = StripControlFlag(rawVal, "&json=0");

            string lower = rawVal.ToLowerInvariant();
            if (lower.StartsWith("http%3a", StringComparison.Ordinal)
                || lower.StartsWith("https%3a", StringComparison.Ordinal))
            {
                int amp = rawVal.IndexOf('&');
                string encoded = amp >= 0 ? rawVal.Substring(0, amp) : rawVal;
                return PercentDecode(encoded).Trim();
            }
            return rawVal.Trim();
        }

        private static string StripControlFlag(string val, string flag)
        {
            string res = val;
            while (true)
            {
                int idx = res.IndexOf(flag, StringComparison.OrdinalIgnoreCase);
                if (idx < 0) break;
                int end = idx + flag.Length;
                if (end == res.Length || res[end] == '&')
                {
                    res = res.Substring(0, idx) + res.Substring(end);
                    continue;
                }
                break;
            }
            return res;
        }

        private static bool ValidateDedicatedTargetUrl(string url, int serverPort)
        {
            if (string.IsNullOrEmpty(url) || url.Length > 8192 || HasControlChars(url))
                return false;
            ParsedUrl p = ParseHttpUrl(url);
            if (p == null) return false;
            if (IsLoopbackHost(p.Host))
            {
                string path = (p.Path ?? "/").ToLowerInvariant();
                if (path.StartsWith("/browser/jump", StringComparison.Ordinal)
                    || path == "/jump"
                    || path.StartsWith("/jump/", StringComparison.Ordinal))
                {
                    return false;
                }
            }
            return true;
        }

        private static ParsedUrl ParseHttpUrl(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return null;
            int sep = raw.IndexOf("://", StringComparison.Ordinal);
            if (sep <= 0) return null;
            string scheme = raw.Substring(0, sep).ToLowerInvariant();
            if (scheme != "http" && scheme != "https") return null;

            string rest = raw.Substring(sep + 3);
            int hashIdx = rest.IndexOf('#');
            if (hashIdx >= 0) rest = rest.Substring(0, hashIdx);

            int slashIdx = rest.IndexOf('/');
            int qIdx = rest.IndexOf('?');
            int authEnd = rest.Length;
            if (slashIdx >= 0 && slashIdx < authEnd) authEnd = slashIdx;
            if (qIdx >= 0 && qIdx < authEnd) authEnd = qIdx;

            string authority = rest.Substring(0, authEnd);
            int atIdx = authority.LastIndexOf('@');
            if (atIdx >= 0) authority = authority.Substring(atIdx + 1);
            if (authority.Length == 0) return null;

            string host;
            int port = (scheme == "https") ? 443 : 80;
            if (authority[0] == '[')
            {
                int close = authority.IndexOf(']');
                if (close < 0) return null;
                host = authority.Substring(1, close - 1);
                if (close + 1 < authority.Length && authority[close + 1] == ':')
                {
                    int p;
                    if (!int.TryParse(authority.Substring(close + 2), out p) || p < 1 || p > 65535)
                        return null;
                    port = p;
                }
            }
            else
            {
                int colon = authority.LastIndexOf(':');
                if (colon >= 0)
                {
                    host = authority.Substring(0, colon);
                    int p;
                    if (!int.TryParse(authority.Substring(colon + 1), out p) || p < 1 || p > 65535)
                        return null;
                    port = p;
                }
                else
                {
                    host = authority;
                }
            }
            if (string.IsNullOrEmpty(host)) return null;

            string path = "/";
            string query = string.Empty;
            string tail = rest.Substring(authEnd);
            if (tail.Length > 0)
            {
                int tq = tail.IndexOf('?');
                if (tq >= 0)
                {
                    path = tq > 0 ? tail.Substring(0, tq) : "/";
                    query = tail.Substring(tq + 1);
                }
                else
                {
                    path = tail;
                }
            }

            return new ParsedUrl
            {
                Raw = raw,
                Scheme = scheme,
                Host = host.ToLowerInvariant(),
                Port = port,
                Path = path,
                Query = query,
            };
        }

        private static bool IsLoopbackHost(string host)
        {
            return string.Equals(host, "127.0.0.1", StringComparison.OrdinalIgnoreCase)
                || string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase);
        }

        private static bool HasControlChars(string s)
        {
            for (int i = 0; i < s.Length; i++)
            {
                if (s[i] < 0x20) return true;
            }
            return false;
        }

        private static string PercentEncode(string s)
        {
            byte[] bytes = Encoding.UTF8.GetBytes(s ?? string.Empty);
            var sb = new StringBuilder(bytes.Length * 2);
            for (int i = 0; i < bytes.Length; i++)
            {
                byte b = bytes[i];
                if ((b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z')
                    || (b >= '0' && b <= '9') || b == '-' || b == '_' || b == '.' || b == '~')
                {
                    sb.Append((char)b);
                }
                else
                {
                    sb.Append('%');
                    sb.Append(b.ToString("X2", CultureInfo.InvariantCulture));
                }
            }
            return sb.ToString();
        }

        private static string PercentDecode(string s)
        {
            if (string.IsNullOrEmpty(s)) return string.Empty;
            var ms = new MemoryStream(s.Length);
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                if (c == '%' && i + 2 < s.Length)
                {
                    int hi = HexVal(s[i + 1]);
                    int lo = HexVal(s[i + 2]);
                    if (hi >= 0 && lo >= 0)
                    {
                        ms.WriteByte((byte)((hi << 4) | lo));
                        i += 2;
                        continue;
                    }
                }
                byte[] utf = Encoding.UTF8.GetBytes(new char[] { c });
                ms.Write(utf, 0, utf.Length);
            }
            return Encoding.UTF8.GetString(ms.ToArray());
        }

        private static int HexVal(char c)
        {
            if (c >= '0' && c <= '9') return c - '0';
            if (c >= 'a' && c <= 'f') return c - 'a' + 10;
            if (c >= 'A' && c <= 'F') return c - 'A' + 10;
            return -1;
        }

        private static bool GetBool(Dictionary<string, object> d, string k, bool defVal)
        {
            object v;
            if (d != null && d.TryGetValue(k, out v) && v is bool)
                return (bool)v;
            return defVal;
        }

        private static int GetInt(Dictionary<string, object> d, string k, int defVal)
        {
            object v;
            if (d != null && d.TryGetValue(k, out v))
            {
                if (v is long) return (int)(long)v;
                if (v is double) return (int)(double)v;
                int parsed;
                if (v is string && int.TryParse((string)v, out parsed)) return parsed;
            }
            return defVal;
        }

        private static string GetString(Dictionary<string, object> d, string k, string defVal)
        {
            object v;
            if (d != null && d.TryGetValue(k, out v) && v is string)
                return (string)v;
            return defVal;
        }

        private static void WriteDryRun(string action, string url, string commandOrTarget, string detail)
        {
            if (!_dryRun || string.IsNullOrEmpty(_dryRunOut)) return;
            try
            {
                string json = "{"
                    + "\"action\":" + MiniJson.Escape(action) + ","
                    + "\"url\":" + MiniJson.Escape(url) + ","
                    + "\"command\":" + MiniJson.Escape(commandOrTarget) + ","
                    + "\"detail\":" + MiniJson.Escape(detail)
                    + "}";
                File.WriteAllText(_dryRunOut, json, new UTF8Encoding(false));
            }
            catch { }
        }
    }
}
