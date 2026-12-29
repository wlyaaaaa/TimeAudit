using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using Map = System.Collections.Generic.Dictionary<string,object>;

internal static class Clip {
    [DllImport("user32.dll")] internal static extern uint GetClipboardSequenceNumber();
    [DllImport("user32.dll")] static extern IntPtr GetClipboardOwner();
    [DllImport("user32.dll")] static extern bool OpenClipboard(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool CloseClipboard();
    [DllImport("user32.dll")] static extern bool EmptyClipboard();
    [DllImport("user32.dll")] static extern bool IsClipboardFormatAvailable(uint fmt);
    [DllImport("user32.dll")] static extern IntPtr GetClipboardData(uint fmt);
    [DllImport("user32.dll")] static extern IntPtr SetClipboardData(uint fmt,IntPtr handle);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern uint RegisterClipboardFormat(string name);
    [DllImport("kernel32.dll")] static extern IntPtr GlobalAlloc(uint flags,IntPtr size);
    [DllImport("kernel32.dll")] static extern IntPtr GlobalLock(IntPtr p);
    [DllImport("kernel32.dll")] static extern bool GlobalUnlock(IntPtr p);
    [DllImport("kernel32.dll")] static extern IntPtr GlobalFree(IntPtr p);
    [DllImport("kernel32.dll")] static extern UIntPtr GlobalSize(IntPtr p);
    static readonly uint PNG=RegisterClipboardFormat("PNG"), Exclude=RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing"),
        Include=RegisterClipboardFormat("CanIncludeInClipboardHistory"), Marker=RegisterClipboardFormat("PersonalOS.ClipboardHistory.RestoreV1");
    static byte[] Read(uint fmt,int limit) {
        IntPtr h=GetClipboardData(fmt);
        int size=checked((int)GlobalSize(h).ToUInt64());
        if(size==0 || size>limit) throw new InvalidDataException();
        IntPtr p=GlobalLock(h);
        if(p==IntPtr.Zero) throw new IOException();
        try { var data=new byte[size]; Marshal.Copy(p,data,0,size); return data; }
        finally { GlobalUnlock(h); }
    }
    static byte[] Encode(Image im,ImageFormat format) {
        using(var buffer=new MemoryStream()) { im.Save(buffer,format); return buffer.ToArray(); }
    }
    internal static Bitmap Decode(byte[] data,int maxWidth,int maxHeight) {
        using(var stream=new MemoryStream(data))
        using(var im=Image.FromStream(stream)) {
            if((long)im.Width*im.Height>24000000) throw new InvalidDataException();
            double ratio=Math.Min(1,Math.Min((double)maxWidth/im.Width,(double)maxHeight/im.Height));
            if(ratio==1) return ((Bitmap)im).Clone(new Rectangle(0,0,im.Width,im.Height),PixelFormat.Format32bppArgb);
            return new Bitmap(im,Math.Max(1,(int)Math.Round(im.Width*ratio)),Math.Max(1,(int)Math.Round(im.Height*ratio)));
        }
    }
    static string ImageId(Bitmap image) {
        var data=image.LockBits(new Rectangle(0,0,image.Width,image.Height),ImageLockMode.ReadOnly,PixelFormat.Format32bppArgb);
        try {
            using(var hash=SHA256.Create()) {
                var prefix=Encoding.ASCII.GetBytes(image.Width+"x"+image.Height+":");
                hash.TransformBlock(prefix,0,prefix.Length,prefix,0);
                var line=new byte[image.Width*4];
                for(int i=0;i<image.Height;i++) {
                    Marshal.Copy(data.Scan0+i*data.Stride,line,0,line.Length);
                    for(int j=0;j<line.Length;j+=4) { byte b=line[j]; line[j]=line[j+2]; line[j+2]=b; }
                    hash.TransformBlock(line,0,line.Length,line,0);
                }
                hash.TransformFinalBlock(new byte[0],0,0);
                return "evt_img_"+BitConverter.ToString(hash.Hash).Replace("-","").ToLowerInvariant();
            }
        } finally { image.UnlockBits(data); }
    }
    internal static Card Temporary(byte[] bytes,string source) {
        using(var im=Decode(bytes,int.MaxValue,int.MaxValue))
        using(var thumb=Decode(bytes,111,58)) {
            byte[] png=Encode(im,ImageFormat.Png);
            return new Card { Id=ImageId(im), Png=png, Thumb=Encode(thumb,ImageFormat.Png), Width=im.Width, Height=im.Height,
                Kind="image", Source=source, Preview="图片 ("+im.Width+" × "+im.Height+")" };
        }
    }
    internal static Card Current(uint sequence) {
        if(!IsClipboardFormatAvailable(PNG) && !IsClipboardFormatAvailable(8) && !IsClipboardFormatAvailable(17)) return null;
        if(!OpenClipboard(IntPtr.Zero)) throw new IOException();
        byte[] data; bool dib;
        try {
            if(IsClipboardFormatAvailable(Exclude) || (IsClipboardFormatAvailable(Include) && BitConverter.ToInt32(Read(Include,16),0)==0)) return null;
            dib=!IsClipboardFormatAvailable(PNG);
            data=dib?Read(IsClipboardFormatAvailable(17)?17u:8u,96*1024*1024):Read(PNG,12*1024*1024);
        } finally { CloseClipboard(); }
        if(dib) {
            int header=BitConverter.ToInt32(data,0), bits=BitConverter.ToUInt16(data,14), palette=BitConverter.ToInt32(data,32);
            if(palette==0 && bits<=8) palette=1<<bits;
            if(header==40 && BitConverter.ToInt32(data,16)==3) header+=12;
            var bmp=new byte[14+data.Length];
            bmp[0]=66; bmp[1]=77;
            BitConverter.GetBytes(bmp.Length).CopyTo(bmp,2);
            BitConverter.GetBytes(14+header+palette*4).CopyTo(bmp,10);
            data.CopyTo(bmp,14); data=bmp;
        }
        Card result=Temporary(data,"本机剪贴板");
        return sequence==GetClipboardSequenceNumber()?result:null;
    }
    internal static uint Restore(IntPtr owner,string id,string text,byte[] png,Action check) {
        var marker=new JavaScriptSerializer().Serialize(new { schema="timeaudit.clipboard-restore.v1",event_id=id,request_id="req_"+Guid.NewGuid().ToString("N") });
        var data=new Dictionary<uint,byte[]>();
        if(png==null) data.Add(13,Encoding.Unicode.GetBytes(text+"\0"));
        else {
            data.Add(PNG,png);
            using(var image=Decode(png,int.MaxValue,int.MaxValue))
            using(var rgb=image.Clone(new Rectangle(0,0,image.Width,image.Height),PixelFormat.Format24bppRgb)) {
                var bmp=Encode(rgb,ImageFormat.Bmp);
                var dib=new byte[bmp.Length-14]; Buffer.BlockCopy(bmp,14,dib,0,dib.Length); data.Add(8,dib);
            }
        }
        data.Add(Marker,Encoding.UTF8.GetBytes(marker+"\0"));
        var pending=new Dictionary<uint,IntPtr>();
        try {
            foreach(var entry in data) {
                IntPtr h=GlobalAlloc(2,(IntPtr)entry.Value.Length);
                pending.Add(entry.Key,h);
                IntPtr p=GlobalLock(h);
                if(p==IntPtr.Zero) throw new IOException();
                try { Marshal.Copy(entry.Value,0,p,entry.Value.Length); } finally { GlobalUnlock(h); }
            }
            check();
            for(int i=0;!OpenClipboard(owner);i++) { if(i>=8) throw new IOException(); Thread.Sleep(10); }
            try {
                if(!EmptyClipboard()) throw new IOException();
                foreach(uint fmt in data.Keys) {
                    if(SetClipboardData(fmt,pending[fmt])==IntPtr.Zero) throw new IOException();
                    pending.Remove(fmt);
                }
            } finally { CloseClipboard(); }
            // Windows may publish another sequence at CloseClipboard (synthesized formats).
            uint sequence=GetClipboardSequenceNumber();
            return GetClipboardOwner()==owner ? sequence : 0;
        } finally { foreach(var ptr in pending.Values) GlobalFree(ptr); }
    }
}

internal sealed class Target {
    [DllImport("user32.dll")] internal static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] internal static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd,out uint pid);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] static extern uint SendInput(uint n,Input[] keys,int size);
    [StructLayout(LayoutKind.Explicit,Size=40)] struct Input {
        [FieldOffset(0)] public int type;
        [FieldOffset(8)] public ushort vk;
        [FieldOffset(12)] public int flags;
    }
    readonly IntPtr hwnd;
    readonly uint tid, pid;
    internal Target(IntPtr h) { hwnd=h; tid=GetWindowThreadProcessId(h,out pid); }
    bool Valid() { uint id; return tid!=0 && GetWindowThreadProcessId(hwnd,out id)==tid && pid==id; }
    internal void Activate() { if(Valid() && GetForegroundWindow()!=hwnd) SetForegroundWindow(hwnd); }
    internal bool Paste(uint sequence,Func<bool> cancelled) {
        if(sequence==0) return false;
        var input=new[]{ new Input{type=1,vk=17},new Input{type=1,vk=86},new Input{type=1,vk=86,flags=2},new Input{type=1,vk=17,flags=2} };
        for(int i=0;i<60;i++) {
            if(cancelled() || !Valid() || Clip.GetClipboardSequenceNumber()!=sequence) return false;
            if(GetForegroundWindow()==hwnd && !new[]{16,17,18,91,92}.Any(k=>GetAsyncKeyState(k)<0))
                return !cancelled() && GetForegroundWindow()==hwnd && Clip.GetClipboardSequenceNumber()==sequence &&
                    SendInput(4,input,Marshal.SizeOf(typeof(Input)))==4;
            Thread.Sleep(8);
        }
        return false;
    }
}

internal static class Bridge {
    internal static string Python=Path.GetFullPath(@".venv\Scripts\python.exe");
    internal static int TransferSeconds=120;
    static async Task<string> Exchange(Process p,string input) {
        using(var stdout=p.StandardOutput)
        using(var stderr=p.StandardError) {
            var stdin=p.StandardInput;
            var output=stdout.ReadToEndAsync();
            var errors=stderr.BaseStream.CopyToAsync(Stream.Null);
            // Redirected stdin is a synchronous pipe. Even closing it belongs off the waiting thread.
            var write=Task.Run(delegate {
                using(stdin) {
                    if(input==null) return;
                    byte[] bytes=Encoding.UTF8.GetBytes(input);
                    stdin.BaseStream.Write(bytes,0,bytes.Length);
                }
            });
            try { await Task.WhenAll(write,output,errors).ConfigureAwait(false); }
            catch(IOException) { return null; } // A killed child can break the pending write.
            return output.Result;
        }
    }
    static string Pipe(string exe,string args,string input,int seconds) {
        var start=new ProcessStartInfo(exe,args) { CreateNoWindow=true, UseShellExecute=false,
            RedirectStandardInput=true, RedirectStandardOutput=true, RedirectStandardError=true,
            StandardOutputEncoding=Encoding.UTF8 };
        var clock=Stopwatch.StartNew();
        Func<int> remaining=()=>(int)Math.Max(0,seconds*1000L-clock.ElapsedMilliseconds);
        using(var p=Process.Start(start)) {
            var exchange=Exchange(p,input);
            if(!p.WaitForExit(remaining()) || !exchange.Wait(remaining())) {
                try { if(!p.HasExited) p.Kill(); }
                catch(InvalidOperationException) { } // Exited between the check and Kill.
                catch(System.ComponentModel.Win32Exception e) { throw new TimeoutException("进程超时",e); }
                throw new TimeoutException();
            }
            if(p.ExitCode!=0 || exchange.Result==null) throw new IOException();
            return exchange.Result;
        }
    }
    internal static void Verify() {
        if(Lease.Read()!=null) return;
        Pipe(@"C:\Program Files\PowerShell\7\pwsh.exe",
            @"-NoProfile -Sta -File C:\ProgramData\PCConfig\AuthorityHost\tools\Invoke-SecretBroker.ps1 -Action VerifyPersonalEnvironment -RootTaskId timeaudit-clipboard-"+
            Guid.NewGuid().ToString("N")+" -PromptId "+Guid.NewGuid().ToString("N")+" -Json",null,360);
    }
    internal static object Transfer(string target,Lease lease,Card c,string text,byte[] png) {
        var json=new JavaScriptSerializer { MaxJsonLength=140000000 };
        var request=new { target=target, generation=lease.Generation, until=lease.Until, event_id=c==null?null:c.Id, text=text,
            png=png==null?null:Convert.ToBase64String(png) };
        string data=json.Serialize(request);
        lease.Check();
        string response;
        try { response=Pipe(Python,"-B -m clipboard_history.quick_transfer",data,TransferSeconds); }
        catch(TimeoutException) { return "传输超时，结果未确认"; }
        var answer=(Map)json.DeserializeObject(response);
        lease.Check();
        if(answer.ContainsKey("png")) return Clip.Temporary(Convert.FromBase64String((string)answer["png"]),"手机新图");
        return (string)answer["message"];
    }
}
