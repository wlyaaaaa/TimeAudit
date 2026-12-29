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
                string reply=Path.Combine(Folder,"reply.json");
                if(File.Exists(reply)) {
                    Console.In.ReadToEnd();
                    for(int i=0;i<400 && !File.Exists(reply+".go");i++) Thread.Sleep(10);
                    Console.Write(File.ReadAllText(reply)); return 0;
                }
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
    bool Above(IntPtr other) {
        int steps=0;
        for(IntPtr h=GetWindow(other,3);h!=IntPtr.Zero && steps++<512;h=GetWindow(h,3)) if(h==Handle) return true;
        return false;
    }
    static void CheckZOrder() {
        int steps=0;
        Assert(!Uncovered((IntPtr)1,delegate {
            if(++steps>3) throw new Exception("Z-order cycle");
            return (IntPtr)(steps==2?3:2);
        },h=>false) && steps==3,"cycle must raise");
        steps=0;
        Assert(!Uncovered((IntPtr)1,delegate {
            if(++steps>512) throw new Exception("unbounded Z-order scan");
            return (IntPtr)(steps+1);
        },h=>false) && steps==512,"unstable order must raise");
        Smoke.Log("z_order_cycle=bounded z_order_limit="+steps);
    }
    void CheckFirstOpen(string station,string ahk,IntPtr previous) {
        Assert(!Visible && edit.IsHandleCreated,"edit not prewarmed");
        var imports=typeof(Picker).GetMethods(System.Reflection.BindingFlags.Static|System.Reflection.BindingFlags.NonPublic)
            .Select(m=>Attribute.GetCustomAttribute(m,typeof(DllImportAttribute)) as DllImportAttribute);
        Assert(!imports.Any(i=>i!=null && i.EntryPoint=="DwmExtendFrameIntoClientArea"),"glass frame on GDI client");
        var activate=requestForeground;
        using(var pending=new ManualResetEventSlim())
        using(var resume=new ManualResetEventSlim()) {
            requestForeground=delegate(IntPtr h) {
                pending.Set();
                return resume.Wait(4000) && activate(h);
            };
            try {
                Assert(Smoke.Launch(station,true,ahk)==0,"AHK message");
                Until(()=>pending.IsSet,"foreground request");
                bool pumped=false;
                BeginInvoke(new Action(()=>pumped=true));
                Until(()=>pumped,"message pump during foreground wait");
                Assert(GetActiveWindow()==previous && !ContainsFocus,"activated before initial paint");
                // IsWindowVisible also checks the desktop, hidden on this station. Check both HWNDs themselves.
                const int visible=0x10000000;
                Assert((GetWindowLongW(Handle,-16)&visible)!=0 && (GetWindowLongW(edit.Handle,-16)&visible)!=0 &&
                    edit.Visible && ClientRectangle.Contains(edit.Bounds),"native window visibility");
                Assert(frame!=null && frame.PixelFormat==PixelFormat.Format32bppRgb && frame.Size==ClientSize,"opaque first page");
                Assert(frame.GetPixel(S(6),S(70)).ToArgb()==Color.FromArgb(247,248,250).ToArgb() &&
                    frame.GetPixel(S(18),S(110)).ToArgb()==Green.ToArgb() &&
                    frame.GetPixel(S(275),S(39)).ToArgb()==Color.White.ToArgb(),"first page colors");
                using(var box=new Bitmap(edit.Width,edit.Height)) {
                    edit.DrawToBitmap(box,edit.ClientRectangle);
                    Assert(box.GetPixel(box.Width-6,box.Height/2).ToArgb()==Color.White.ToArgb(),"native edit background");
                }
                Smoke.Log("before_activation=visible first_frame="+frame.Width+"x"+frame.Height+" rgb=opaque edit=white pump=responsive");
            } finally {
                resume.Set(); requestForeground=activate;
            }
            Until(()=>Visible && edit.Focused,"first open");
        }
    }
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
        History.FileName=Path.Combine(Smoke.Folder,"clipboard_history.sqlite3");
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
            Smoke.Log(String.Format("fixture_first_page_ms={0:F2} count={1}",watch.Elapsed.TotalMilliseconds,first.Count));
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
            Smoke.Log(String.Format("fixture_recent_ms={0:F2} fixture_incremental_ms={1:F2} fixture_indexed_ms={2:F2} fixture_substring_ms={3:F2}",
                recentMs,refreshMs,indexMs,watch.Elapsed.TotalMilliseconds));
            Assert(recent.Count!=0 && pics.Length!=0,"fixture read-only search");
            foreach(var pic in pics) using(var thumb=Clip.Decode(live.Image(pic,true),111,58)) Assert(thumb.Width>0,"live thumbnail");
            var item=recent.First(x=>!x.Image && x.Preview.Length>=5);
            string fragment=item.Preview.Substring(1,3);
            Assert(live.Search(fragment).Count!=0,"live substring");
            Smoke.Log("fixture_readonly recent="+recent.Count+" images_decoded="+pics.Length+" substring=pass");
            var opposite=live.Search("x == y").First();
            Assert(live.Body(opposite).Contains("x == y"),"equality ranking");
            using(var write=new History(true)) {
                write.Toggle(opposite,lease);
                foreach(string q in new[]{"x != y","X+y","x 😁 y","égal != ü"}) {
                    var result=live.Search(q);
                    Assert(!result[0].Loose && live.Body(result[0]).IndexOf(q,StringComparison.OrdinalIgnoreCase)>=0,"exact "+q);
                    Assert(live.Search(q,null,true).First().Id==result[0].Id,"indexed preview "+q);
                    if(q=="x != y") Assert(result.Count==200 && result[1].Pinned && result[1].Loose,"rank before limit");
                }
                write.Toggle(opposite,lease);
            }
        }
        lease.Check();
        Bridge.Python=File.ReadAllText(Path.Combine(Smoke.Folder,"python.txt"));
        object reject=Bridge.Transfer("phone",lease,new Card { Id="fixture" },new string('x',100001),null);
        Assert((string)reject=="文字过长或格式不支持","transfer preflight");
        Smoke.Log("python_pipe=pass (oversize rejection, no transfer)");
        // All UI transfers below use the isolated child, even if a test fails.
        Bridge.Python=Application.ExecutablePath;
        Bridge.TransferSeconds=1;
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
            sink.FormBorderStyle=FormBorderStyle.None; sink.StartPosition=FormStartPosition.Manual;
            sink.Bounds=Screen.FromPoint(Cursor.Position).Bounds;
            sink.Controls.Add(field); sink.Show(); sink.Activate(); field.Focus();
            IntPtr handle=Find(); uint pid;
            uint tid=GetWindowThreadProcessId(handle,out pid);
            Assert(pid==Process.GetCurrentProcess().Id,"wrong process");
            Action toggle=delegate { Assert(PostMessage(handle,ToggleMessage,sink.Handle,IntPtr.Zero),"post toggle"); };
            Until(()=>home.Count==200,"warm metadata");
            string ahk=Path.Combine(Smoke.Folder,"invoke.ahk");
            var functions=File.ReadAllText(ahk).Replace("TimeAudit.QuickClipboard",NameKey);
            File.WriteAllText(ahk,"#Requires AutoHotkey v2.0\n#NoTrayIcon\nglobal quickExe := \"\"\n"+functions+
                "\nShowQuickClipboard("+sink.Handle.ToInt64()+")\n",Encoding.UTF8);
            CheckZOrder();
            CheckFirstOpen(station,ahk,sink.Handle);
            Smoke.Log("AHK_v2_controller=pass");
            Assert(GetActiveWindow()==Handle && GetFocus()==edit.Handle,"edit focus");
            // The non-input desktop has no system foreground. Observe its actual active window instead.
            Smoke.Log("station_foreground_null="+(Target.GetForegroundWindow()==IntPtr.Zero)+" active="+(GetActiveWindow()==Handle)+" topmost="+((GetWindowLongW(Handle,-20)&8)!=0)+" above="+Above(sink.Handle));
            if(Target.GetForegroundWindow()==IntPtr.Zero) foreground=GetActiveWindow;
            Func<bool> front=()=>FocusedWindow() && edit.Focused && (GetWindowLongW(Handle,-20)&8)!=0 && Above(sink.Handle);
            Assert(front() && sink.Bounds.Contains(Bounds),"covered first open");
            SetWindowPos(Handle,new IntPtr(-2),0,0,0,0,0x13);
            Assert((GetWindowLongW(Handle,-20)&8)==0,"simulate lost topmost");
            toggle(); Until(front,"restore topmost instead of hiding");
            opened=Stopwatch.GetTimestamp();
            sink.Activate(); field.Focus();
            Assert(Visible && !FocusedWindow(),"visible without focus");
            toggle(); Until(front,"reactivate instead of hiding");
            SetWindowPos(sink.Handle,new IntPtr(-1),0,0,0,0,0x13);
            Assert(!Above(sink.Handle) && FocusedWindow(),"simulate covering topmost window");
            Smoke.Log("cover_style="+GetWindowLongW(sink.Handle,-16).ToString("x")+" cover_exstyle="+GetWindowLongW(sink.Handle,-20).ToString("x"));
            Assert(!Presented(),"covered picker cannot count as presented");
            int request=session;
            toggle(); Until(()=>session!=request && !opening,"toggle through occlusion");
            Assert(front(),"raise through occlusion");
            SetWindowPos(sink.Handle,new IntPtr(-2),0,0,0,0,0x13);
            Smoke.Log("lost_topmost=restored unfocused_toggle=reactivated occlusion=restored");
            var popup=Handle;
            toggle(); Until(()=>!Visible,"first close");
            var active=foreground; foreground=()=>IntPtr.Zero;
            toggle(); Until(()=>Visible,"open without foreground");
            Until(()=>!Visible,"dismiss without activation");
            foreground=active;
            Smoke.Log("never_activated=auto_dismissed");
            int baseline=Windows(tid);
            var opens=new List<double>();
            for(int i=0;i<50;i++) {
                var sw=Stopwatch.StartNew();
                toggle(); Until(()=>Visible && edit.Focused,"show");
                opens.Add(sw.Elapsed.TotalMilliseconds);
                uint currentPid; GetWindowThreadProcessId(Find(),out currentPid);
                Assert(Find()==handle && currentPid==pid && popup==Handle && rows.Count==200,"identity or metadata");
                Assert(front(),"topmost, z-order and focus on reopen");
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
            edit.Text="a != b";
            Assert(rows.Single().Preview=="old a != b","raw preview");
            Until(()=>!searching,"complete long search");
            Assert(index==0 && rows[0].Preview.Contains("A != B") && rows[2].Loose,"late exact match wins");
            edit.Text="x != y"; Key(Keys.Enter); edit.Text="x == y";
            Until(()=>!searching,"superseded enter");
            Assert(Visible && !busy && rows[0].Preview.Contains("x == y"),"cancel superseded paste");
            edit.Text="a != b"; Key(Keys.Enter); Until(()=>!Visible && !busy,"long early enter");
            Assert(Clipboard.GetText().EndsWith(" A != B"),"early enter waited for long match");
            toggle(); Until(front,"long search reopen");
            edit.Text="x != y";
            Assert(rows.Count==0,"opposite operator preview");
            Key(Keys.Enter); Until(()=>!Visible && !busy,"early enter");
            Assert(Clipboard.GetText()=="if (x != y) {return y + 3;}","exact paste after async scan");
            toggle(); Until(()=>Visible && edit.Focused,"search reopen");
            field.Clear();
            Smoke.Log("operators_emoji_unicode=pass pinned_loose_after_exact=pass long_tail=pass early_enter=pass");
            string reply=Path.Combine(Smoke.Folder,"reply.json");
            File.WriteAllText(reply,"{\"message\":\"laptop receipt\"}");
            Bridge.TransferSeconds=5;
            Act("laptop"); sink.Activate(); Until(()=>!Visible,"blur during transfer");
            toggle(); Until(front,"reopen during transfer");
            Assert(transferring && message.Contains("正在发给笔记本"),"missing progress");
            foreach(string op in Commands) { Act(op); Assert(message.Contains("请稍候") && message.Contains(progress),"busy action feedback"); }
            File.WriteAllText(reply+".go","");
            Until(()=>!transferring,"delayed response");
            Assert(message=="laptop receipt","lost receipt");
            File.Delete(reply+".go");
            using(var db=new History()) File.WriteAllText(reply,"{\"png\":\""+Convert.ToBase64String(db.Image(home.First(c=>c.Image),true))+"\"}");
            Act("fetch"); toggle(); Until(()=>!Visible,"hide during fetch");
            File.WriteAllText(reply+".go","");
            Until(()=>!transferring,"hidden response");
            toggle(); Until(front,"reopen after fetch");
            Assert(phone!=null && SelectedId()==phone.Id && message.Contains("已取回"),"lost hidden image");
            File.Delete(reply); Bridge.TransferSeconds=1;
            Smoke.Log("transfer_blur_reopen=pass busy_feedback=pass receipt=pass hidden_fetch=pass");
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
            Assert(!busy && home.Count==0 && frame==null,"locked cache");
            Lease.Path=Path.Combine(Smoke.Folder,"missing.json");
            Assert(Lease.Read()==null,"missing state");
            Lease.Path=Path.Combine(Smoke.Folder,"expired.json");
            if(File.Exists(Lease.Path)) { Assert(Lease.Read()==null,"expired grant"); Smoke.Log("expired_state=closed"); }
            Lease.Path=real;
            Until(()=>lease!=null && rows.Count==200 && edit.Focused,"unlock");
            Key(Keys.Escape); Assert(!Visible,"escape");
            toggle(); Until(()=>Visible && edit.Focused,"blur open");
            sink.Activate(); field.Focus();
            Until(()=>!Visible,"dismiss after focus loss");
            Smoke.Log("locked_state=closed unreadable_state=closed cache_cleared=pass recovery=pass escape=pass blur=pass");
        }
    }
}
