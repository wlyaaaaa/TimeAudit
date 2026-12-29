using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

// A desktop alone shares the user's clipboard. Put the child in its own window station too.
internal static class Smoke {
    internal static readonly string Folder=AppDomain.CurrentDomain.BaseDirectory;
    internal static void Log(string s) { File.AppendAllText(Path.Combine(Folder,"result.txt"),s+Environment.NewLine); }
    internal static void Check(bool condition,string test) { if(!condition) throw new Exception(test); }
    [StructLayout(LayoutKind.Sequential,CharSet=CharSet.Unicode)] struct Startup {
        internal int size; internal string reserved,desktop,title;
        internal int x,y,w,h,cx,cy,fill,flags;
        internal short show,unused; internal IntPtr data,input,output,error;
    }
    [StructLayout(LayoutKind.Sequential)] struct Info { internal IntPtr process,thread; internal uint pid,tid; }
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern IntPtr CreateWindowStation(string name,int flags,uint access,IntPtr sec);
    [DllImport("user32.dll",SetLastError=true)] static extern bool SetProcessWindowStation(IntPtr station);
    [DllImport("user32.dll")] static extern IntPtr GetProcessWindowStation();
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool GetUserObjectInformation(IntPtr h,int type,StringBuilder value,int size,out int needed);
    static string StationName(IntPtr h) {
        var name=new StringBuilder(256); int n;
        Success(GetUserObjectInformation(h,2,name,512,out n),"station name");
        Check(!String.Equals(name.ToString(),"WinSta0",StringComparison.OrdinalIgnoreCase),"interactive station");
        return name.ToString();
    }
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern IntPtr CreateDesktop(string name,IntPtr device,IntPtr mode,int flags,uint access,IntPtr sec);
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool CreateProcess(string app,StringBuilder line,IntPtr p,IntPtr t,bool inherit,uint flags,IntPtr env,string cwd,ref Startup startup,out Info info);
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr handle,uint timeout);
    [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr process,out uint code);
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr process,uint code);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    static void Success(bool ok,string name) { Check(ok,name+" "+Marshal.GetLastWin32Error()); }
    internal static int Launch(string name,bool duplicate,string script=null) {
        var startup=new Startup { size=Marshal.SizeOf(typeof(Startup)),desktop=name+@"\Hidden" };
        string path=Application.ExecutablePath;
        if(script!=null) path=@"C:\Program Files\AutoHotkey\v2\AutoHotkey64.exe";
        string args=script==null?name+(duplicate?" duplicate":""):"/ErrorStdOut=UTF-8 \""+script+"\"";
        Info info;
        Success(CreateProcess(path,new StringBuilder("\""+path+"\" "+args),IntPtr.Zero,IntPtr.Zero,
            false,0x08000000,IntPtr.Zero,null,ref startup,out info),"CreateProcess");
        try {
            if(WaitForSingleObject(info.process,duplicate?5000u:60000u)!=0) {
                TerminateProcess(info.process,1); throw new Exception("timeout");
            }
            uint result; Success(GetExitCodeProcess(info.process,out result),"exit"); return (int)result;
        } finally { CloseHandle(info.thread); CloseHandle(info.process); }
    }
    [STAThread] static int Main(string[] args) {
        try {
            if(args.Length==3 && args[2]=="clipboard_history.quick_transfer") {
                File.WriteAllText(Path.Combine(Folder,"blocked.pid"),Process.GetCurrentProcess().Id.ToString());
                Thread.Sleep(15000); // Never read stdin. Bound the fixture's lifetime even on regression.
                return 1;
            }
            if(args.Length==0) {
                IntPtr station=CreateWindowStation(null,0,0x10000000,IntPtr.Zero);
                Success(station!=IntPtr.Zero,"CreateWindowStation");
                string name=StationName(station);
                Success(SetProcessWindowStation(station),"SetProcessWindowStation");
                Success(CreateDesktop("Hidden",IntPtr.Zero,IntPtr.Zero,0,0x10000000,IntPtr.Zero)!=IntPtr.Zero,"CreateDesktop");
                return Launch(name,false);
            }
            Check(StationName(GetProcessWindowStation())==args[0],"wrong station");
            return Picker.TestRun(args[0],args.Length>1);
        } catch(Exception e) { Log(e.GetType().Name+" "+e.Message+" "+e.StackTrace); return 1; }
    }
}

internal sealed partial class Picker {
    [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern IntPtr FindWindowEx(IntPtr parent,IntPtr prev,string cls,string title);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h,int msg,IntPtr w,IntPtr l);
    [DllImport("user32.dll")] static extern bool IsHungAppWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd,out uint pid);
    [DllImport("user32.dll")] static extern IntPtr GetFocus();
    [DllImport("user32.dll")] static extern IntPtr GetActiveWindow();
    [DllImport("user32.dll")] static extern bool EnumThreadWindows(uint tid,Visit visit,IntPtr param);
    delegate bool Visit(IntPtr h,IntPtr param);
    static void Assert(bool ok,string test) { Smoke.Check(ok,test); }
    static IntPtr Find() { return FindWindowEx(new IntPtr(-3),IntPtr.Zero,null,NameKey); }
    static void Until(Func<bool> ok,string what) {
        var clock=Stopwatch.StartNew();
        while(!ok()) {
            Application.DoEvents();
            if(clock.ElapsedMilliseconds>5000) throw new Exception(what+" timeout");
            Thread.Yield();
        }
    }
    static int Windows(uint tid) {
        int count=0; EnumThreadWindows(tid,delegate { count++; return true; },IntPtr.Zero); return count;
    }
    internal static int TestRun(string name,bool duplicate) {
        NameKey+="."+name;
        if(duplicate) { Main(); return 0; }
        var lease=Lease.Read();
        Assert(lease!=null,"live state unavailable");
        double[] times=new double[101];
        for(int i=0;i<times.Length;i++) { var sw=Stopwatch.StartNew(); lease.Check(); times[i]=sw.Elapsed.TotalMilliseconds; }
        Array.Sort(times);
        Smoke.Log(String.Format("lease_median_ms={0:F3} lease_p95_ms={1:F3}",times[50],times[95]));
        using(var live=new History()) {
            var watch=Stopwatch.StartNew();
            var first=live.Search("",limit:Page);
            Smoke.Log(String.Format("real_first_page_ms={0:F2} count={1}",watch.Elapsed.TotalMilliseconds,first.Count));
            watch.Restart();
            var recent=live.Search("");
            double recentMs=watch.Elapsed.TotalMilliseconds; watch.Restart();
            var refreshed=live.Search("",recent);
            double refreshMs=watch.Elapsed.TotalMilliseconds; watch.Restart();
            Assert(refreshed.Count==200 && refreshed.Select(c=>c.Id).Distinct().Count()==200,"incremental window");
            var indexed=live.Search("图片",null,true);
            double indexMs=watch.Elapsed.TotalMilliseconds; watch.Restart();
            var pics=live.Search("图片").Where(x=>x.Image).ToArray();
            Assert(indexed.Any(c=>c.Image),"indexed picture preview");
            Smoke.Log(String.Format("real_recent_ms={0:F2} real_incremental_ms={1:F2} real_indexed_ms={2:F2} real_substring_ms={3:F2}",
                recentMs,refreshMs,indexMs,watch.Elapsed.TotalMilliseconds));
            Assert(recent.Count!=0 && pics.Length!=0,"real read-only search");
            foreach(var pic in pics) using(var thumb=Clip.Decode(live.Image(pic,true),111,58)) Assert(thumb.Width>0,"live thumbnail");
            var item=recent.First(x=>!x.Image && x.Preview.Length>=5);
            string fragment=item.Preview.Substring(1,3);
            Assert(live.Search(fragment).Count!=0,"live substring");
            Smoke.Log("real_readonly recent="+recent.Count+" images_decoded="+pics.Length+" substring=pass");
        }
        lease.Check();
        Bridge.Python=File.ReadAllText(Path.Combine(Smoke.Folder,"python.txt"));
        object reject=Bridge.Transfer("phone",lease,new Card { Id="fixture" },new string('x',100001),null);
        Assert((string)reject=="文字过长或格式不支持","transfer preflight");
        Smoke.Log("python_pipe=pass (oversize rejection, no transfer)");
        // All UI transfers below use the non-reading fixture, even if a test fails.
        Bridge.Python=Application.ExecutablePath;
        Bridge.TransferSeconds=1;
        History.FileName=Path.Combine(Smoke.Folder,"clipboard_history.sqlite3");
        int code=1;
        EventHandler run=null;
        run=delegate {
            Application.Idle-=run;
            try {
                var ctl=(Controller)NativeWindow.FromHandle(Find());
                Assert(ctl!=null,"message-only controller");
                Assert(Smoke.Launch(name,true)==0,"duplicate process did not exit");
                ctl.window.Exercise(name);
                code=0;
            } catch(Exception e) { Smoke.Log(e.GetType().Name+" "+e.Message+" "+e.StackTrace); }
            Application.ExitThread();
        };
        Application.Idle+=run;
        Main();
        return code;
    }
    void Snapshot(string name) {
        Refresh(); edit.Refresh();
        using(var image=new Bitmap(Width,Height)) {
            DrawToBitmap(image,ClientRectangle);
            image.Save(Path.Combine(Smoke.Folder,"..",name+".png"),ImageFormat.Png);
        }
    }
    void Key(Keys key) {
        Message m=Message.Create(edit.Handle,0x100,(IntPtr)key,IntPtr.Zero);
        edit.PreProcessMessage(ref m);
    }
    void CheckBlockedTransfer(Card card) {
        byte[] png=card.Png;
        card.Png=new byte[4*1024*1024];
        var clock=Stopwatch.StartNew();
        Act("phone");
        Assert(transferring,"transfer did not start");
        Until(()=>!transferring,"blocked stdin");
        Assert(message.Contains("超时"),"missing timeout receipt");
        card.Png=png;
        int pid=int.Parse(File.ReadAllText(Path.Combine(Smoke.Folder,"blocked.pid")));
        try {
            using(var child=Process.GetProcessById(pid))
                Assert(child.WaitForExit(1000),"blocked child still running");
        } catch(ArgumentException) { } // The process has already exited.
        Smoke.Log("blocked_stdin=timeout transfer_released=pass child_exited=pass elapsed_ms="+clock.ElapsedMilliseconds);
    }
    void Exercise(string station) {
        using(var sink=new Form())
        using(var field=new TextBox()) {
            sink.Controls.Add(field); sink.Show(); sink.Activate(); field.Focus();
            IntPtr handle=Find(); uint pid;
            uint tid=GetWindowThreadProcessId(handle,out pid);
            Assert(pid==Process.GetCurrentProcess().Id,"wrong process");
            Action toggle=delegate { Assert(PostMessage(handle,ToggleMessage,sink.Handle,IntPtr.Zero),"post toggle"); };
            Until(()=>home.Count==11,"warm metadata");
            string ahk=Path.Combine(Smoke.Folder,"invoke.ahk");
            var functions=File.ReadAllText(ahk).Replace("TimeAudit.QuickClipboard",NameKey);
            File.WriteAllText(ahk,"#Requires AutoHotkey v2.0\n#NoTrayIcon\nglobal quickExe := \"\"\n"+functions+
                "\nShowQuickClipboard("+sink.Handle.ToInt64()+")\n",Encoding.UTF8);
            Assert(Smoke.Launch(station,true,ahk)==0,"AHK message");
            Until(()=>Visible && edit.Focused,"first open");
            Smoke.Log("AHK_v2_controller=pass");
            Assert(GetActiveWindow()==Handle && GetFocus()==edit.Handle,"edit focus");
            var popup=Handle;
            toggle(); Until(()=>!Visible,"first close");
            int baseline=Windows(tid);
            var opens=new List<double>();
            for(int i=0;i<50;i++) {
                var sw=Stopwatch.StartNew();
                toggle(); Until(()=>Visible && edit.Focused,"show");
                opens.Add(sw.Elapsed.TotalMilliseconds);
                uint currentPid; GetWindowThreadProcessId(Find(),out currentPid);
                Assert(Find()==handle && currentPid==pid && popup==Handle && rows.Count==11,"identity or metadata");
                Assert(!IsHungAppWindow(Handle) && !IsHungAppWindow(handle),"hung");
                Assert(GetFocus()==edit.Handle && GetActiveWindow()==Handle,"wrong active edit");
                toggle(); Until(()=>!Visible,"hide");
                Assert(GetActiveWindow()==sink.Handle && GetFocus()==field.Handle,"wrong restored focus");
                Assert(Windows(tid)==baseline && !IsHungAppWindow(Handle),"window leak or hung");
            }
            opens.Sort();
            Smoke.Log(String.Format("opens=50 median_ms={0:F3} p95_ms={1:F3} max_ms={2:F3} pid={3} windows={4} hung=0 focus_errors=0 leaks=0",
                (opens[24]+opens[25])/2,opens[47],opens[49],pid,baseline));
            Assert((opens[24]+opens[25])/2<30,"median");
            toggle(); Until(()=>Visible && edit.Focused,"edit");
            SearchEdit.SendMessage(edit.Handle,0x10d,IntPtr.Zero,null);
            foreach(var k in new[]{Keys.Down,Keys.Up,Keys.Enter,Keys.Escape}) Key(k);
            Assert(edit.Composing && index==0 && !busy && Visible,"IME conflict");
            SearchEdit.SendMessage(edit.Handle,0x10e,IntPtr.Zero,null);
            Key(Keys.PageDown); Assert(index==5,"PageDown"); Key(Keys.PageUp); Assert(index==0,"PageUp");
            ScrollBy(-120); Assert(index==1 && first==1,"wheel");
            Key(Keys.Up); Assert(index==0,"up");
            edit.Text="https or";
            Until(()=>!searching && rows.Count==1 && rows[0].Kind=="url","FTS prefix");
            edit.Text="日程"; edit.Text="会议";
            Until(()=>!searching && rows.Count==6,"debounced search");
            Act("pin"); Until(()=>rows[0].Pinned && !busy,"pin");
            Notice(""); Snapshot("quick-native");
            Act("pin"); Until(()=>!rows[0].Pinned && !busy,"unpin");
            edit.Text="图片"; Until(()=>!searching && rows.Count==5 && photos.Count==5,"thumbnails");
            Key(Keys.Down); Notice(""); Snapshot("quick-native-images");
            var selected=rows[index];
            CheckBlockedTransfer(selected);
            Act("copy"); Until(()=>!Visible && !busy,"copy image");
            Assert(Clipboard.ContainsData("PNG") && Clipboard.ContainsData(DataFormats.Dib),"image formats");
            var fallback=Clip.Current(Clip.GetClipboardSequenceNumber());
            Assert(fallback!=null && fallback.Id==selected.Id,"image pixel roundtrip");
            toggle(); Until(()=>Visible && edit.Focused,"text");
            Key(Keys.Enter); Until(()=>!Visible && !busy,"paste return");
            Assert(GetActiveWindow()==sink.Handle && GetFocus()==field.Handle,"paste target");
            string text=Clipboard.GetText();
            Assert(text.StartsWith("会议改到") && Clipboard.ContainsData("PersonalOS.ClipboardHistory.RestoreV1"),"text + lineage");
            bool injected=field.Text==text;
            if(!injected) field.Paste();
            Assert(field.Text==text,"paste to isolated edit");
            uint stamp=Clip.Restore(sink.Handle,"fixture","before",null,lease.Check);
            Assert(stamp==Clip.GetClipboardSequenceNumber(),"sequence after closing clipboard");
            Clip.Restore(sink.Handle,"fixture","after",null,lease.Check);
            Assert(!target.Paste(stamp,()=>false) && field.Text==text,"stale paste suppression");
            Smoke.Log("ime_messages=pass wheel=pass search=pass pin_toggle=pass PNG+DIB=pass marker=pass original_focus=pass paste="+
                (injected?"SendInput":"EDIT.Paste (non-interactive station)"));
            toggle(); Until(()=>Visible && edit.Focused,"before lock");
            edit.Text="会议"; string real=Lease.Path;
            Lease.Path=Path.Combine(Smoke.Folder,"locked.json");
            Until(()=>lease==null && rows.Count==0 && !edit.Visible && edit.Text=="" && photos.Count==0,"fail closed");
            Assert(!busy && home.Count==0,"locked cache");
            Lease.Path=Path.Combine(Smoke.Folder,"missing.json");
            Assert(Lease.Read()==null,"missing state");
            Lease.Path=Path.Combine(Smoke.Folder,"expired.json");
            if(File.Exists(Lease.Path)) { Assert(Lease.Read()==null,"expired grant"); Smoke.Log("expired_state=closed"); }
            Lease.Path=real;
            Until(()=>lease!=null && rows.Count==11 && edit.Focused,"unlock");
            Key(Keys.Escape); Assert(!Visible,"escape");
            toggle(); Until(()=>Visible && edit.Focused,"blur open");
            sink.Activate(); field.Focus();
            Until(()=>!Visible,"dismiss after focus loss");
            Smoke.Log("locked_state=closed unreadable_state=closed cache_cleared=pass recovery=pass escape=pass blur=pass");
        }
    }
}
