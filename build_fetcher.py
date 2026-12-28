"""Build the Windows Research worker using the installed CPython and .NET compiler."""
import os
from pathlib import Path
import shutil
import subprocess
import sys


def build():
    root = Path(__file__).resolve().parent
    folder = root / "work" / "research-fetcher"
    folder.mkdir(parents=True, exist_ok=True)
    base = Path(sys.base_prefix)
    dll = f"python{sys.version_info.major}{sys.version_info.minor}"
    for name in (dll + ".dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        shutil.copyfile(base / name, folder / name)
    paths = [base / "Lib", base / "DLLs", root]
    (folder / (dll + "._pth")).write_text("\n".join(map(str, paths)), encoding="utf8")
    source = folder / "launcher.cs"
    source.write_text(f"""
using System.Runtime.InteropServices;
class Fetcher {{
    [DllImport("{dll}.dll", CallingConvention=CallingConvention.Cdecl)]
    static extern int Py_Main(int count, System.IntPtr args);
    static int Main() {{
        string[] argv = {{System.Reflection.Assembly.GetExecutingAssembly().Location,
                         "-I", "-S", "-B", "-m", "agency.fetch_worker"}};
        var args = Marshal.AllocHGlobal((argv.Length + 1) * System.IntPtr.Size);
        for (int i = 0; i < argv.Length; i++)
            Marshal.WriteIntPtr(args, i * System.IntPtr.Size, Marshal.StringToHGlobalUni(argv[i]));
        Marshal.WriteIntPtr(args, argv.Length * System.IntPtr.Size, System.IntPtr.Zero);
        return Py_Main(argv.Length, args);
    }}
}}
""", encoding="utf8")
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    exe = folder / "research-fetcher.exe"
    subprocess.run([compiler, "/nologo", "/platform:x64", f"/out:{exe}", source], check=True)
    print(exe)


if __name__ == "__main__":
    build()
