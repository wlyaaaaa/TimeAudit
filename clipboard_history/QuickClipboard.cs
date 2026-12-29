using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

internal sealed class SearchEdit : TextBox {
    internal bool Composing;
    internal void Prepare() { if(!IsHandleCreated) CreateHandle(); }
    [DllImport("user32.dll",CharSet=CharSet.Unicode)] internal static extern IntPtr SendMessage(IntPtr h,int msg,IntPtr w,string l);
    protected override void OnHandleCreated(EventArgs e) {
        base.OnHandleCreated(e);
        SendMessage(Handle,0x1501,(IntPtr)1,"搜索剪贴板…");
    }
    protected override void WndProc(ref Message m) {
        if(m.Msg==0x10d) Composing=true;
        if(m.Msg==0x10e || m.Msg==8) Composing=false;
        base.WndProc(ref m);
    }
}

internal sealed partial class Picker : Form {
    static string NameKey="TimeAudit.QuickClipboard";
    const int ToggleMessage=0x8000+71;
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] static extern IntPtr MonitorFromPoint(Point p,int flags);
    [DllImport("shcore.dll")] static extern int GetDpiForMonitor(IntPtr mon,int type,out uint x,out uint y);
    [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr h,int key,ref int value,int size);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int w,int height,uint flags);
    [DllImport("user32.dll")] static extern bool RedrawWindow(IntPtr h,IntPtr rect,IntPtr region,uint flags);
    [DllImport("user32.dll")] static extern int GetWindowLongW(IntPtr h,int index);
    [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr hwnd,uint cmd);
    [StructLayout(LayoutKind.Sequential)] struct WindowRect { internal int left,top,right,bottom; }
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hwnd,out WindowRect rect);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr hwnd,int key,out int value,int size);
    const int TopmostStyle=0x8;
    // Form.TopMost makes SetVisibleCore call FocusActiveControlInternal even with
    // ShowWithoutActivation. Keep the native style without that managed side effect.
    protected override CreateParams CreateParams {
        get { var p=base.CreateParams; p.ExStyle|=TopmostStyle; return p; }
    }
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override void OnHandleCreated(EventArgs e) {
        base.OnHandleCreated(e);
        int round=2;
        DwmSetWindowAttribute(Handle,33,ref round,4); // DWMWA_WINDOW_CORNER_PREFERENCE
    }
    sealed class Controller : NativeWindow {
        internal readonly Picker window;
        internal Controller(Picker p) {
            window=p;
            CreateHandle(new CreateParams { Caption=NameKey, Parent=new IntPtr(-3) });
        }
        protected override void WndProc(ref Message m) {
            if(m.Msg==ToggleMessage) window.Toggle(m.WParam);
            else base.WndProc(ref m);
        }
    }
    [STAThread] static void Main() {
        bool first;
        using(var mutex=new Mutex(true,@"Local\"+NameKey,out first)) {
            if(!first) return;
            SetProcessDpiAwarenessContext(new IntPtr(-4));
            Application.EnableVisualStyles();
            using(var picker=new Picker()) Application.Run();
        }
    }

    readonly Controller controller;
    readonly SearchEdit edit=new SearchEdit { BorderStyle=BorderStyle.None, MaxLength=512, BackColor=Color.White, ForeColor=Color.FromArgb(32,33,36) };
    readonly System.Windows.Forms.Timer poll=new System.Windows.Forms.Timer { Interval=1000 };
    readonly System.Windows.Forms.Timer debounce=new System.Windows.Forms.Timer { Interval=50 };
    readonly System.Windows.Forms.Timer blur=new System.Windows.Forms.Timer { Interval=180 };
    readonly System.Windows.Forms.Timer receipt=new System.Windows.Forms.Timer { Interval=3200 };
    readonly Dictionary<string,Bitmap> photos=new Dictionary<string,Bitmap>();
    readonly HashSet<string> loading=new HashSet<string>();
    List<Card> home=new List<Card>(), rows=new List<Card>();
    Target target;
    Lease lease;
    TaskCompletionSource<bool> initial;
    Card current,phone;
    string message="", query="", progress="";
    object pendingReceipt;
    int index,first,hover=-1,wheel;
    volatile int session,revision,epoch;
    bool opening,watching,reading,busy,verifying,searching,manual,pastePending,force=true;
    bool transferring { get { return progress!=""; } }
    long opened;
    float zoom=1;
    uint sequence;
    const int Page=5;

    Picker() {
        Text="TimeAudit 快捷剪贴板";
        FormBorderStyle=FormBorderStyle.None; ShowInTaskbar=false;
        AutoScaleMode=AutoScaleMode.None; StartPosition=FormStartPosition.Manual;
        DoubleBuffered=true; BackColor=Color.FromArgb(247,248,250);
        Controls.Add(edit);
        edit.Visible=false;
        edit.GotFocus+=delegate { ShowReceipt(); };
        edit.TextChanged+=delegate {
            debounce.Stop(); revision++; first=index=0; manual=pastePending=false;
            query=String.IsNullOrWhiteSpace(edit.Text)?"":edit.Text;
            searching=query!="";
            if(searching) {
                rows=home.Where(c=>c.Raw.IndexOf(query,StringComparison.OrdinalIgnoreCase)>=0).ToList();
                debounce.Start(); SelectRow(0);
            }
            else Populate(null);
        };
        edit.MouseWheel+=delegate(object sender,MouseEventArgs e) {
            ScrollBy(e.Delta);
            if(e is HandledMouseEventArgs) ((HandledMouseEventArgs)e).Handled=true;
        };
        debounce.Tick+=delegate { debounce.Stop(); Search(); };
        poll.Tick+=delegate {
            if(lease!=null && !lease.Active) Apply(null);
            ShowReceipt(); Watch();
        };
        blur.Tick+=delegate { blur.Stop(); if(Visible && !verifying && !FocusedWindow()) Dismiss(false); };
        receipt.Tick+=delegate { Notice(""); };
        Arrange();
        // RefreshHome posts its preview here. Create both HWNDs while still hidden.
        if(!IsHandleCreated) CreateHandle();
        edit.Prepare();
        controller=new Controller(this);
        poll.Start(); Watch();
    }
    protected override void OnFormClosed(FormClosedEventArgs e) {
        controller.DestroyHandle(); Application.ExitThread(); base.OnFormClosed(e);
    }
    void Arrange() {
        var point=Cursor.Position;
        Rectangle area=Screen.FromPoint(point).WorkingArea;
        uint dpi,y;
        float scale=GetDpiForMonitor(MonitorFromPoint(point,2),0,out dpi,out y)==0?dpi/96f:1;
        zoom=Math.Min(scale,Math.Min(area.Width/452f,area.Height/612f));
        int w=S(436), h=S(596), gap=S(16);
        Bounds=new Rectangle(Math.Max(area.Left,area.Right-w-gap),Math.Max(area.Top,area.Bottom-h-gap),w,h);
        if(edit.Font.Size!=S(17) || edit.Font.Unit!=GraphicsUnit.Pixel) {
            Font old=edit.Font;
            edit.Font=new Font("Microsoft YaHei UI",S(17),GraphicsUnit.Pixel);
            if(old!=Font) old.Dispose();
        }
        edit.SetBounds(S(57),S(39)-edit.PreferredHeight/2,S(348),edit.PreferredHeight);
    }
    int S(int v) { return (int)Math.Round(v*zoom); }
    void Notice(string value) {
        receipt.Stop(); message=value=="" && lease!=null?progress:value;
        if(value!="") receipt.Start();
        Invalidate();
    }
    void Apply(Lease value) {
        if(value!=null && !value.Active) value=null;
        if(lease==null ? value==null : lease.Same(value)) return;
        epoch++; lease=value; revision++; force=true; sequence=0;
        initial=value==null?null:new TaskCompletionSource<bool>();
        DropFrame();
        home=new List<Card>(); rows=new List<Card>(); phone=current=null; pendingReceipt=null;
        foreach(var photo in photos.Values) photo.Dispose();
        photos.Clear(); loading.Clear(); edit.Clear(); edit.ClearUndo(); edit.Visible=value!=null;
        if(value!=null && Visible && ContainsFocus) edit.Focus();
        first=index=0; Notice("");
    }
    static Func<IntPtr> foreground=Target.GetForegroundWindow;
    static Func<IntPtr,bool> requestForeground=Target.SetForegroundWindow;
    bool FocusedWindow() {
        return foreground()==Handle && ContainsFocus;
    }
    // Z order can change between calls. On an unstable chain, raise rather than hide.
    static bool Uncovered(IntPtr h,Func<IntPtr,uint,IntPtr> next,Predicate<IntPtr> covers) {
        var seen=new HashSet<IntPtr> { h };
        for(int i=0;i<512;i++) {
            h=next(h,3); // GW_HWNDPREV
            if(h==IntPtr.Zero) return true;
            if(!seen.Add(h) || covers(h)) return false;
        }
        return false;
    }
    bool Presented() {
        if(!Visible || !FocusedWindow() || (GetWindowLongW(Handle,-20)&TopmostStyle)==0) return false;
        // A non-activating topmost window can cover the picker without changing the foreground.
        int x=Left+Width/2,y=Top+Height/2;
        return Uncovered(Handle,GetWindow,delegate(IntPtr h) {
            WindowRect r; int cloaked;
            const int visible=0x10000000, minimized=0x20000000, transparent=0x20;
            return (GetWindowLongW(h,-16)&(visible|minimized))==visible && (GetWindowLongW(h,-20)&transparent)==0 && GetWindowRect(h,out r) &&
                x>=r.left && x<r.right && y>=r.top && y<r.bottom &&
                (DwmGetWindowAttribute(h,14,out cloaked,4)!=0 || cloaked==0);
        });
    }
    async void Toggle(IntPtr previous) {
        if(opening) return;
        if(Presented()) { Dismiss(true); return; }
        blur.Stop();
        opening=true; int token=++session;
        if(!Visible || previous!=Handle && previous!=IntPtr.Zero) target=new Target(previous);
        uint seq=0;
        var value=await Task.Run(delegate {
            var access=Lease.Read();
            if(access!=null) seq=Clip.GetClipboardSequenceNumber();
            return access;
        });
        if(token!=session) return;
        Apply(value);
        if(initial!=null && !initial.Task.IsCompleted) {
            var ready=initial.Task;
            RefreshHome();
            await Task.WhenAny(ready,Task.Delay(200));
            if(token!=session) return;
        }
        if(current!=null && sequence!=seq) { current=null; Populate(null); }
        Arrange();
        hover=-1;
        // Show used to synchronously activate the EDIT before the first client paint.
        // Prepare the cache while hidden, then flush both HWNDs before asking for focus.
        if(!Visible) { first=index=0; HomeFrame(); }
        opened=Stopwatch.GetTimestamp();
        if(!Visible) Show();
        if(token!=session || !Visible) return;
        SetWindowPos(Handle,new IntPtr(-1),0,0,0,0,0x13); // TOPMOST, NOMOVE | NOSIZE | NOACTIVATE
        RedrawWindow(Handle,IntPtr.Zero,IntPtr.Zero,0x185); // INVALIDATE | ERASE | ALLCHILDREN | UPDATENOW
        if(token!=session || !Visible) return;
        opening=false;
        poll.Interval=200;
        if(!FocusedWindow()) {
            // Keep pumping messages even if Windows delays the foreground handoff.
            blur.Interval=350; blur.Start();
            var hwnd=Handle;
            ThreadPool.QueueUserWorkItem(delegate { if(token==session) requestForeground(hwnd); });
        }
        if(transferring) Notice("");
        ShowReceipt();
        if(lease!=null) { RefreshHome(); if(seq!=sequence) ReadCurrent(); }
    }
    void Dismiss(bool restore) {
        session++; opening=false; blur.Stop(); poll.Interval=1000;
        Hide(); edit.Clear(); phone=null; first=index=0;
        Populate(null); Notice("");
        if(restore && target!=null) target.Activate();
    }
    protected override void WndProc(ref Message m) {
        base.WndProc(ref m);
        if(m.Msg==6 && Visible) {
            if((m.WParam.ToInt64()&65535)!=0) {
                // WA_ACTIVE may arrive after the worker returns, even without actual foreground.
                if(foreground()==Handle) blur.Stop();
            } else if(!verifying) {
                blur.Stop();
                pastePending=false;
                int left=180-(int)((Stopwatch.GetTimestamp()-opened)*1000/Stopwatch.Frequency);
                // Hide outside WM_ACTIVATE, after a possible focus change has settled.
                blur.Interval=Math.Max(1,left); blur.Start();
            }
        }
    }

    // Only one refresh is outstanding. data_version also catches writes to an already open WAL.
    History feed;
    string signature;
    async void Watch() {
        if(watching) return;
        watching=true;
        try {
            int old=epoch;
            var value=await Task.Run(()=>Lease.Read());
            if(old!=epoch) return;
            Apply(value);
            if(lease!=null) { RefreshHome(); if(Visible) ReadCurrent(); }
            else if(feed!=null && !refreshing) {
                var closed=feed; feed=null; await Task.Run(()=>closed.Dispose());
            }
        } finally { watching=false; }
    }
    bool refreshing;
    async void RefreshHome() {
        if(refreshing) return;
        refreshing=true;
        int old=epoch; var authority=lease;
        bool required=force; force=false;
        var cached=home;
        var ready=initial;
        try {
            var result=await Task.Run(delegate {
                if(feed==null) feed=new History();
                string path=History.FileName;
                var stamp=File.GetLastWriteTimeUtc(path).Ticks+"/"+File.GetLastWriteTimeUtc(path+"-wal").Ticks+"/"+feed.Version();
                if(!required && signature==stamp) return null;
                authority.Check();
                if(ready!=null) {
                    var preview=feed.Search("",limit:Page);
                    authority.Check();
                    BeginInvoke(new Action(delegate {
                        if(old!=epoch || ready.Task.IsCompleted) return;
                        home=preview; Populate(null); ready.TrySetResult(true);
                    }));
                }
                var list=feed.Search("",required?null:cached);
                authority.Check();
                signature=stamp;
                return list;
            });
            if(old!=epoch || result==null) return;
            DropFrame(); home=result;
            if(current!=null && home.Any(c=>c.Id==current.Id)) current=null;
            if(query=="") Populate(SelectedId());
            else if(!debounce.Enabled) Search();
        } catch {
            var broken=feed; feed=null; force=true;
            if(broken!=null) ThreadPool.QueueUserWorkItem(delegate { broken.Dispose(); });
            if(old==epoch && Visible) Notice("历史暂不可用");
        } finally {
            refreshing=false;
            if(old==epoch && ready!=null) { initial=null; ready.TrySetResult(false); }
        }
    }
    async void ReadCurrent() {
        if(reading) return;
        reading=true;
        int old=epoch;
        try {
            uint seq=await Task.Run(()=>Clip.GetClipboardSequenceNumber());
            if(old!=epoch || seq==sequence) return;
            string keep=SelectedId();
            current=null; sequence=seq; Populate(keep);
            var authority=lease;
            Card fallback=await Task.Run(delegate {
                authority.Check();
                var item=Clip.Current(seq);
                authority.Check();
                return item;
            });
            if(old==epoch && fallback!=null && !home.Any(c=>c.Id==fallback.Id)) {
                current=fallback; Populate(index==0?null:SelectedId());
            }
        } catch(IOException) { sequence=0; }
          catch { /* Unsupported clipboard format. The collector remains independent. */ }
        finally { reading=false; }
    }
    async void Search() {
        if(lease==null || query=="") return;
        searching=true;
        int id=++revision;
        string q=query;
        var authority=lease;
        try {
            Func<bool,List<Card>> lookup=delegate(bool indexedOnly) {
                authority.Check();
                using(var db=new History(false,()=>revision!=id)) {
                    var list=db.Search(q,null,indexedOnly); authority.Check(); return list;
                }
            };
            // A token hit can have the opposite operator. Only show literal hints until the scan finishes.
            if(rows.Count<Page) {
                var hints=await Task.Run(()=>lookup(true));
                if(id!=revision) return;
                ShowResults(History.Rank(rows.Concat(hints.Where(h=>!h.Loose && !rows.Any(c=>c.Id==h.Id)))));
            }
            var result=await Task.Run(()=>lookup(false));
            if(id!=revision) return;
            ShowResults(result);
            if(pastePending && Visible && ContainsFocus && !edit.Composing) Act("paste");
        } catch { if(id==revision) Notice("搜索暂不可用"); }
        finally { if(id==revision) { searching=pastePending=false; Invalidate(); } }
    }
    void ShowResults(List<Card> result) {
        string keep=manual?SelectedId():null;
        rows=result; SelectId(keep);
    }
    string SelectedId() { return index<rows.Count?rows[index].Id:null; }
    void Populate(string keep) {
        if(query!="") return;
        rows=new List<Card>(home);
        foreach(var card in new[]{current,phone}) if(card!=null && rows.All(r=>r.Id!=card.Id))
            rows.Insert(rows.TakeWhile(r=>r.Pinned).Count(),card);
        SelectId(keep);
    }
    void SelectId(string key) { SelectRow(key==null?0:Math.Max(0,rows.FindIndex(c=>c.Id==key))); }
    void SelectRow(int n,bool user=false) {
        if(user) { manual=rows.Count>0; pastePending=false; }
        index=Math.Max(0,Math.Min(rows.Count-1,n));
        first=Math.Max(0,Math.Min(Math.Min(index,Math.Max(first,index-Page+1)),rows.Count-Page));
        Thumbnails(); Invalidate();
    }
    async void Thumbnails() {
        var wanted=rows.Skip(first).Take(Page).Concat(home.Take(Page)).Where(r=>r.Image).ToList();
        foreach(var key in photos.Keys.Where(k=>!wanted.Any(c=>c.Id==k)).ToArray()) { photos[key].Dispose(); photos.Remove(key); }
        if(lease==null) return;
        int old=epoch;
        var authority=lease;
        foreach(var card in wanted) {
            if(photos.ContainsKey(card.Id) || !loading.Add(card.Id)) continue;
            try {
                var bmp=await Task.Run(delegate {
                    authority.Check();
                    if(card.Thumb!=null) return Clip.Decode(card.Thumb,111,58);
                    using(var db=new History()) return Clip.Decode(db.Image(card,true),111,58);
                });
                if(old==epoch && authority.Active && rows.Skip(first).Take(Page).Concat(home.Take(Page)).Any(c=>c.Id==card.Id)) {
                    photos[card.Id]=bmp; Invalidate();
                } else bmp.Dispose();
            } catch { /* A single bad image must not hide the remaining rows. */ }
            finally { if(old==epoch) loading.Remove(card.Id); }
            if(old!=epoch) return;
        }
    }

    void ShowReceipt() {
        if(pendingReceipt==null || !Visible || lease==null || !lease.Active || !FocusedWindow()) return;
        var answer=pendingReceipt; pendingReceipt=null;
        if(answer is Card) {
            phone=(Card)answer; edit.Clear(); Populate(phone.Id); Notice("已取回手机新图");
        } else Notice((string)answer);
    }
    async void Act(string what) {
        bool remote=what=="fetch" || what=="phone" || what=="laptop";
        if(lease==null || !lease.Active) return;
        if(remote && transferring) { Notice(progress+" 请稍候"); return; }
        if(!remote && busy) return;
        Card c=what=="fetch"?null:rows.ElementAtOrDefault(index);
        if(c==null && what!="fetch") return;
        if(remote) {
            progress=what=="fetch"?"正在取手机新图…":what=="phone"?"正在发给手机…":"正在发给笔记本…";
            Notice("");
        } else busy=true;
        int old=epoch, token=session;
        IntPtr owner=Handle;
        var authority=lease;
        try {
            Action check=delegate {
                authority.Check();
                if(old!=epoch || !remote && token!=session) throw new OperationCanceledException();
            };
            object answer=await Task.Run<object>(delegate {
                check();
                if(what=="pin") using(var db=new History(true)) return db.Toggle(c,authority);
                string text=null; byte[] png=null;
                if(c!=null && c.Png!=null) png=c.Png;
                else if(c!=null) using(var db=new History()) {
                    if(c.Image) png=db.Image(c,false); else text=db.Body(c);
                }
                check();
                if(what=="paste" || what=="copy") return Clip.Restore(owner,c.Id,text,png,check);
                return Bridge.Transfer(what,authority,c,text,png);
            });
            if(old!=epoch || !authority.Active || !remote && token!=session) return;
            if(remote) pendingReceipt=answer;
            else if(answer is bool) {
                if((bool)answer) { if(c==current) current=null; if(c==phone) phone=null; }
                force=true; RefreshHome(); Notice((bool)answer?"已置顶":"已取消置顶");
            } else if(answer is uint) {
                var destination=target;
                Dismiss(true);
                if(what=="copy") return;
                int after=session; uint seq=(uint)answer;
                bool sent=await Task.Run(()=>destination.Paste(seq,()=>session!=after || !authority.Same(Lease.Read())));
                if(!sent && session==after && epoch==old) {
                    bool same=await Task.Run(()=>Clip.GetClipboardSequenceNumber()==seq);
                    if(session==after) Toast(same?"已复制，请手动粘贴":"剪贴板已更换，未粘贴");
                }
            }
        } catch {
            if(old==epoch && authority.Active) {
                if(remote) pendingReceipt="传输失败，请重试";
                else if(token==session) Notice("操作失败，请重试");
            }
        } finally {
            if(remote) { progress=""; Notice(""); ShowReceipt(); }
            else busy=false;
        }
    }
    sealed class Hint : Form {
        internal void Present() {
            int round=2; DwmSetWindowAttribute(Handle,33,ref round,4);
            SetWindowPos(Handle,new IntPtr(-1),0,0,0,0,0x0053); // SHOWWINDOW | NOACTIVATE | NOMOVE | NOSIZE
        }
        protected override void OnPaint(PaintEventArgs e) {
            TextRenderer.DrawText(e.Graphics,Text,Font,ClientRectangle,Ink,TextFormatFlags.HorizontalCenter|TextFormatFlags.VerticalCenter);
        }
        protected override CreateParams CreateParams {
            get { var p=base.CreateParams; p.ExStyle|=0x08000080; return p; }
        }
    }
    async void Toast(string text) {
        using(var tip=new Hint { FormBorderStyle=FormBorderStyle.None, ShowInTaskbar=false, Text=text, BackColor=Color.White,
            StartPosition=FormStartPosition.Manual, Bounds=new Rectangle(Right-S(252),Bottom-S(54),S(252),S(54)) })
        using(var font=new Font("Microsoft YaHei UI",S(15),GraphicsUnit.Pixel)) {
            tip.Font=font;
            tip.Present();
            await Task.Delay(1600);
        }
    }
    async void Unlock() {
        if(verifying) return;
        verifying=true;
        try { await Task.Run(()=>Bridge.Verify()); }
        catch { Notice("未能解锁，请重试"); }
        finally { verifying=false; Watch(); }
    }
    protected override bool ProcessCmdKey(ref Message msg, Keys key) {
        if(edit.Composing) return base.ProcessCmdKey(ref msg,key);
        switch(key) {
            case Keys.Escape: Dismiss(true); return true;
            case Keys.Enter:
                if(searching && !manual) {
                    pastePending=true;
                    if(debounce.Enabled) { debounce.Stop(); Search(); }
                } else Act("paste");
                return true;
            case Keys.Up: case Keys.Down: case Keys.PageUp: case Keys.PageDown:
                SelectRow(index+(key==Keys.Up?-1:key==Keys.Down?1:key==Keys.PageUp?-Page:Page),true); return true;
        }
        return base.ProcessCmdKey(ref msg,key);
    }
    void ScrollBy(int delta) {
        wheel+=delta; int steps=wheel/120; wheel%=120;
        if(steps!=0) { hover=-1; first=Math.Max(0,Math.Min(rows.Count-Page,first-steps)); SelectRow(index-steps,true); }
    }
    protected override void OnMouseWheel(MouseEventArgs e) { ScrollBy(e.Delta); }
    int Hit(int x,int y) {
        int row=first+(y-76)/90;
        return x>=15 && x<421 && y>=76 && y<526 && (y-76)%90<84 && row<rows.Count?row:-1;
    }
    protected override void OnMouseMove(MouseEventArgs e) {
        int x=(int)(e.X/zoom),y=(int)(e.Y/zoom), h=Hit(x,y);
        if(hover!=h) { hover=h; Invalidate(); }
        Cursor=h>=0 || y>=534 && y<578 || lease==null && UnlockBox.Contains(x,y)?Cursors.Hand:Cursors.Default;
    }
    protected override void OnMouseLeave(EventArgs e) { hover=-1; Invalidate(); }
    static readonly Rectangle UnlockBox=new Rectangle(137,274,162,44);
    static readonly string[] Commands={"laptop","phone","fetch"}, Labels={"发给笔记本","发给手机","取手机新图"}, Icons={"\ue770","\ue8ea","\ueb9f"};
    protected override void OnMouseDown(MouseEventArgs e) {
        int x=(int)(e.X/zoom),y=(int)(e.Y/zoom);
        if(lease==null) { if(UnlockBox.Contains(x,y) && e.Button==MouseButtons.Left) Unlock(); return; }
        edit.Focus();
        int n=Hit(x,y);
        if(n>=0) {
            SelectRow(n,true);
            if(e.Button==MouseButtons.Left) Act(x>=378?"copy":x>=340?"pin":"paste");
        } else if(e.Button==MouseButtons.Left && y>=534 && y<578) Act(Commands[Math.Min(2,x/145)]);
    }

    static readonly Color Green=Color.FromArgb(0,166,80), Ink=Color.FromArgb(32,33,36), Gray=Color.FromArgb(103,109,119),
        Line=Color.FromArgb(226,230,235), Tint=Color.FromArgb(238,250,244);
    static void Box(Graphics g,Rectangle r,Color fill,Color edge) {
        using(var path=new GraphicsPath())
        using(var pen=new Pen(edge))
        using(var brush=new SolidBrush(fill)) {
            path.AddArc(r.X,r.Y,20,20,180,90); path.AddArc(r.Right-20,r.Y,20,20,270,90);
            path.AddArc(r.Right-20,r.Bottom-20,20,20,0,90); path.AddArc(r.X,r.Bottom-20,20,20,90,90);
            path.CloseFigure(); g.FillPath(brush,path); g.DrawPath(pen,path);
        }
    }
    static readonly Dictionary<int,Font> fonts=new Dictionary<int,Font>();
    static void Label(Graphics g,string value,int x,int y,int width,int size,Color color,bool icon=false,bool center=false,int lines=1) {
        if(String.IsNullOrEmpty(value)) return;
        int key=icon?-size:size;
        Font font;
        if(!fonts.TryGetValue(key,out font)) fonts[key]=font=new Font(icon?"Segoe Fluent Icons":"Microsoft YaHei UI",size,GraphicsUnit.Pixel);
        using(var brush=new SolidBrush(color))
        using(var format=new StringFormat { Alignment=center?StringAlignment.Center:StringAlignment.Near,
            LineAlignment=StringAlignment.Center,Trimming=StringTrimming.EllipsisCharacter,
            FormatFlags=lines==1?StringFormatFlags.NoWrap:StringFormatFlags.LineLimit }) {
            float height=(float)Math.Ceiling(font.GetHeight(g)*lines)+1;
            g.DrawString(value,font,brush,new RectangleF(x,y-height/2,width,height),format);
        }
    }
    static string Caption(Card c) {
        if(c.Source!=null) return c.Source;
        DateTime time;
        if(!DateTime.TryParse(c.Time,out time)) return "";
        int age=(int)(DateTime.Now-time).TotalMinutes;
        string kind=c.Image?"":c.Kind=="url"?"链接 · ":c.Kind=="file_paths"?"文件路径 · ":"文本 · ";
        return kind+(age<1?"刚刚":age<60?age+" 分钟前":time.ToString("MM-dd HH:mm"));
    }
    // Reopening an unchanged first page only needs a blit. Never retain search text or temporary cards here.
    Bitmap frame;
    long frameMinute;
    void DropFrame() {
        if(frame!=null) frame.Dispose();
        frame=null;
    }
    Bitmap HomeFrame() {
        if(lease!=null && lease.Active && index==0 && hover<0 && query=="" && message=="" && rows.Count==home.Count &&
            home.Count>0 && home.Take(Page).All(c=>!c.Image || photos.ContainsKey(c.Id))) {
            long minute=DateTime.UtcNow.Ticks/TimeSpan.TicksPerMinute;
            if(frame==null || frameMinute!=minute || frame.Size!=ClientSize) {
                DropFrame(); frameMinute=minute;
                frame=new Bitmap(ClientSize.Width,ClientSize.Height,System.Drawing.Imaging.PixelFormat.Format32bppRgb);
                using(var surface=Graphics.FromImage(frame)) DrawPage(surface);
            }
            return frame;
        }
        return null;
    }
    protected override void OnPaint(PaintEventArgs e) {
        var image=HomeFrame();
        if(image==null) DrawPage(e.Graphics);
        else e.Graphics.DrawImageUnscaled(image,0,0);
    }
    void DrawPage(Graphics g) {
        g.Clear(BackColor);
        using(var edge=new Pen(Line)) g.DrawRectangle(edge,0,0,ClientSize.Width-1,ClientSize.Height-1);
        g.ScaleTransform(zoom,zoom);
        g.SmoothingMode=SmoothingMode.AntiAlias; g.TextRenderingHint=System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        if(lease==null || !lease.Active) {
            Box(g,UnlockBox,Green,Green);
            Label(g,verifying?"等待验证…":"解锁个人资料",137,296,162,16,Color.White,false,true);
            Label(g,message,0,354,436,14,Gray,false,true);
            return;
        }
        Box(g,new Rectangle(15,18,406,42),Color.White,Color.FromArgb(211,218,226));
        Label(g,"\ue721",20,39,36,17,Ink,true,true);
        if(rows.Count==0 && !searching) Label(g,query==""?"暂无记录":"没有匹配的记录",0,295,436,16,Gray,false,true);
        for(int i=first;i<Math.Min(first+Page,rows.Count);i++) {
            int y=76+(i-first)*90;
            Card c=rows[i]; bool active=i==index;
            Box(g,new Rectangle(15,y,406,84),active?Tint:i==hover?Color.FromArgb(238,241,245):Color.White,Line);
            if(active) using(var bar=new SolidBrush(Green)) g.FillRectangle(bar,15,y+2,6,80);
            if(c.Image) {
                Bitmap image;
                if(photos.TryGetValue(c.Id,out image)) {
                    float scale=Math.Max(111f/image.Width,58f/image.Height);
                    float w=111/scale,h=58/scale;
                    g.DrawImage(image,new RectangleF(34,y+13,111,58),new RectangleF((image.Width-w)/2,(image.Height-h)/2,w,h),GraphicsUnit.Pixel);
                }
            }
            int x=c.Image?153:36;
            Label(g,c.Preview,x,y+31,339-x,c.Image?15:16,Ink,false,false,c.Image?1:2);
            Label(g,Caption(c),x,y+66,339-x,13,Gray);
            Label(g,c.Pinned?"\ue840":"\ue718",340,y+42,38,17,c.Pinned?Green:Gray,true,true);
            Label(g,"\ue8c8",378,y+42,38,17,Ink,true,true);
        }
        if(rows.Count>Page) using(var pen=new Pen(Color.FromArgb(174,181,189),3) { StartCap=LineCap.Round,EndCap=LineCap.Round }) {
            float h=Math.Max(24,440f*Page/rows.Count), y=78+(440-h)*first/(rows.Count-Page);
            g.DrawLine(pen,428,y,428,y+h);
        }
        using(var pen=new Pen(Line)) g.DrawLine(pen,1,532,435,532);
        for(int i=0;i<3;i++) {
            Label(g,Icons[i],i*145+14,557,32,18,Ink,true,true);
            Label(g,Labels[i],i*145+47,557,98,15,Ink);
        }
        Label(g,message,0,581,436,13,Gray,false,true);
    }
}
