using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using Map = System.Collections.Generic.Dictionary<string,object>;

// Mirror personal_environment.validate_state / _active. Cache parsing, never the decision.
internal sealed class Lease {
    internal static string Path = @"E:\Data\PCConfig\SecretBroker\personal-environment-state.json";
    [DllImport("ntdll.dll")] static extern int NtQuerySystemInformation(int kind, [Out] long[] data, int size, IntPtr len);
    static readonly long Boot = BootTime();
    static long BootTime() {
        var data = new long[6];
        return NtQuerySystemInformation(3,data,48,IntPtr.Zero)<0 ? 0 : (data[0]-data[4]-116444736000000000L)/10000000;
    }
    internal long Generation, Until;
    long start, tick, stop;
    static string previous;
    static Lease parsed;
    static readonly object gate = new object();
    static readonly Regex hash = new Regex(@"\A[0-9a-f]{64}\z");
    static void Require(bool ok) { if (!ok) throw new InvalidDataException(); }
    static long Num(Map d, string key) {
        object n=d[key];
        Require((n is int || n is long) && Convert.ToInt64(n)>=0);
        return Convert.ToInt64(n);
    }
    static void ValidateStorage(Map s, long generation) {
        var volumes=(object[])s["volumes"];
        var ids=new HashSet<string>(); var identities=new HashSet<string>(); var roots=new HashSet<string>();
        var states=new HashSet<string>();
        var id=new Regex(@"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\z");
        Require(s.Count==5 && volumes.Length<=2 && (bool)s["required"]==(volumes.Length>0) &&
            ((string)s["reason"]).Length<=160 && (volumes.Length==0 ? (string)s["identity"]=="" : id.IsMatch((string)s["identity"])));
        foreach(Map v in volumes) {
            string status=(string)v["status"];
            Require(v.Count==7 && id.IsMatch((string)v["id"]) && ids.Add((string)v["id"]) &&
                id.IsMatch((string)v["identity"]) && identities.Add((string)v["identity"]) &&
                "unknown closed opening ready closing busy error".Split().Contains(status) && ((string)v["reason"]).Length<=160 &&
                Num(v,"observed_generation")<=generation && Num(v,"observed_unix")>=0);
            states.Add(status);
            foreach(string root in (object[])v["roots"]) Require("pictures videos music media personal_data".Split().Contains(root) && roots.Add(root));
        }
        Require((string)s["status"]==(states.Count==0 ? "not_required" : states.Count==1 ? states.First() :
            states.Contains("error") ? "error" : states.Contains("busy") ? "busy" : "partial"));
    }
    static Lease Parse(string json) {
        var d=(Map)new JavaScriptSerializer().DeserializeObject(json);
        Require(d.Count==9 && (string)d["schema"]=="pcconfig.personal-environment-state.v9" && (string)d["phase"]=="unlocked");
        long gen=Num(d,"generation"), mins=Num(d,"default_minutes");
        Require(mins>=30 && mins<=4320 && Num(d,"updated_unix")>=0);
        ValidateStorage((Map)d["storage"],gen);
        var seen=new HashSet<string>();
        foreach(string h in (object[])d["lock_event_hashes"]) Require(hash.IsMatch(h) && seen.Add(h));
        seen.Clear();
        var requests=(object[])d["verification_requests"];
        Require(requests.Length<=128);
        foreach(Map r in requests) {
            Require(r.Count==7 && hash.IsMatch((string)r["request_hash"]) && seen.Add((string)r["request_hash"]) &&
                hash.IsMatch((string)r["root_task_hash"]) && hash.IsMatch((string)r["prompt_hash"]) && Num(r,"generation")>=0 &&
                Num(r,"deadline_unix_ms")-Num(r,"visible_unix_ms")==300000 &&
                "pending completed cancelled timed_out superseded".Split().Contains((string)r["outcome"]));
        }
        var g=(Map)d["grant"];
        long boot=Num(g,"boot_unix"), start=Num(g,"issued_unix"), end=Num(g,"expires_unix");
        long tick=Num(g,"issued_tick_ms"), stop=Num(g,"expires_tick_ms");
        string hsh=(string)g["verification_hash"];
        Require(g.Count==6 && Boot>0 && Math.Abs(boot-Boot)<=2 && start>=boot && end-start>=1800 && end-start<=259200 &&
            stop-tick==(end-start)*1000 && (hsh=="" || hash.IsMatch(hsh)));
        return new Lease { Generation=gen, Until=end, start=start, tick=tick, stop=stop };
    }
    internal bool Active {
        get {
            long now=(DateTime.UtcNow.Ticks-621355968000000000L)/10000000;
            long ms=(long)(Stopwatch.GetTimestamp()*(1000.0/Stopwatch.Frequency));
            return start<=now && now<Until && tick<=ms && ms<stop;
        }
    }
    internal static Lease Read() {
        try {
            lock(gate) {
                string json=File.ReadAllText(Path,new UTF8Encoding(false,true));
                if(json!=previous) {
                    previous=json; parsed=null;
                    parsed=Parse(json);
                }
                return parsed!=null && parsed.Active ? parsed : null;
            }
        } catch { return null; }
    }
    internal bool Same(Lease other) { return other!=null && Generation==other.Generation && Until==other.Until; }
    internal void Check() { if(!Same(Read())) throw new UnauthorizedAccessException(); }
}

internal sealed class Card {
    internal string Id, Kind, Preview, Time, Pin, Source;
    internal byte[] Png, Thumb;
    internal int Width, Height;
    internal bool Image { get { return Kind=="image"; } }
    internal bool Pinned { get { return !String.IsNullOrEmpty(Pin); } }
}

internal sealed class History : IDisposable {
    const string lib="winsqlite3.dll";
    delegate int Progress(IntPtr arg);
    [DllImport(lib)] static extern int sqlite3_open_v2(byte[] name,out IntPtr db,int flags,IntPtr vfs);
    [DllImport(lib)] static extern int sqlite3_close(IntPtr db);
    [DllImport(lib)] static extern int sqlite3_busy_timeout(IntPtr db,int ms);
    [DllImport(lib)] static extern void sqlite3_progress_handler(IntPtr db,int step,Progress cb,IntPtr data);
    [DllImport(lib,CharSet=CharSet.Unicode,ExactSpelling=true)] static extern int sqlite3_prepare16_v2(IntPtr db,string sql,int n,out IntPtr stmt,IntPtr tail);
    [DllImport(lib,CharSet=CharSet.Unicode,ExactSpelling=true)] static extern int sqlite3_bind_text16(IntPtr stmt,int i,string v,int n,IntPtr free);
    [DllImport(lib)] static extern int sqlite3_bind_blob(IntPtr stmt,int i,byte[] v,int n,IntPtr free);
    [DllImport(lib)] static extern int sqlite3_step(IntPtr stmt);
    [DllImport(lib)] static extern int sqlite3_finalize(IntPtr stmt);
    [DllImport(lib)] static extern IntPtr sqlite3_column_text16(IntPtr stmt,int col);
    [DllImport(lib)] static extern int sqlite3_column_bytes(IntPtr stmt,int col);
    [DllImport(lib)] static extern IntPtr sqlite3_column_blob(IntPtr stmt,int col);
    [DllImport(lib)] static extern int sqlite3_changes(IntPtr db);
    static readonly IntPtr Copy=new IntPtr(-1);
    IntPtr db, stmt;
    Progress callback;
    internal static string FileName;
    internal static void Locate() {
        string root=Environment.GetEnvironmentVariable("PERSONALOS_CLIPBOARD_DATA_ROOT");
        if(String.IsNullOrEmpty(root)) {
            var registry=(Map)new JavaScriptSerializer().DeserializeObject(File.ReadAllText(@"E:\PCConfig\registries\password_center_machine.json"));
            root=(string)((Map)((Map)registry["broker"])["runtime"])["clipboard_history_data_root"];
        }
        FileName=Path.Combine(root,"clipboard_history.sqlite3");
    }
    internal History(bool write=false,Func<bool> cancelled=null) {
        if(FileName==null) Locate();
        var uri=new Uri(FileName).AbsoluteUri+(write?"?mode=rw":"?mode=ro");
        int result=sqlite3_open_v2(Encoding.UTF8.GetBytes(uri+"\0"),out db,64|(write?2:1),IntPtr.Zero);
        if(result!=0) { Dispose(); throw new IOException("open "+result); }
        sqlite3_busy_timeout(db,150);
        if(!write) Run("PRAGMA mmap_size=134217728",delegate {});
        if(cancelled!=null) {
            callback=delegate { return cancelled()?1:0; };
            sqlite3_progress_handler(db,2000,callback,IntPtr.Zero);
        }
    }
    public void Dispose() { sqlite3_close(db); GC.KeepAlive(callback); }
    string Text(int col) { return Marshal.PtrToStringUni(sqlite3_column_text16(stmt,col))??""; }
    byte[] Blob() {
        var bytes=new byte[sqlite3_column_bytes(stmt,0)];
        Marshal.Copy(sqlite3_column_blob(stmt,0),bytes,0,bytes.Length);
        return bytes;
    }
    void Run(string sql,Action row=null,params object[] values) {
        int rc=sqlite3_prepare16_v2(db,sql,-1,out stmt,IntPtr.Zero);
        if(rc!=0) throw new IOException("prepare "+rc);
        try {
            for(int i=0;i<values.Length;i++) {
                var b=values[i] as byte[];
                rc=b==null ? sqlite3_bind_text16(stmt,i+1,values[i].ToString(),-1,Copy) : sqlite3_bind_blob(stmt,i+1,b,b.Length,Copy);
                if(rc!=0) throw new IOException("bind "+rc);
            }
            while((rc=sqlite3_step(stmt))==100) row();
            if(rc!=101) throw new IOException("step "+rc);
        } finally { sqlite3_finalize(stmt); }
    }
    internal string Version() {
        string v=null;
        Run("PRAGMA data_version",()=>v=Text(0));
        return v;
    }
    internal List<Card> Search(string query,List<Card> cached=null,bool indexedOnly=false,int limit=200) {
        var rows=new List<Card>();
        string[] words=Regex.Matches(query,@"[\p{L}\p{N}_]+").Cast<Match>().Select(m=>"\""+m.Value+"\"").ToArray();
        string fts=words.Length>0 ? String.Join(" AND ",words)+"*" : "";
        Action add=()=>rows.Add(new Card { Id=Text(0), Time=Text(1), Kind=Text(2), Preview=Regex.Replace(Text(3),@"\s+"," ").Trim(), Pin=Text(4) });
        const string cols="SELECT e.event_id,e.observed_at_utc,e.payload_type,substr(b.content_text,1,200),";
        const string where=" JOIN blobs b ON b.blob_id=e.blob_id WHERE e.event_kind='observation' AND e.observation_kind<>'history_restore'";
        if(query=="") {
            Run(cols+"p.pinned_at FROM clipboard_pins p CROSS JOIN events e USING(event_id)"+where+" ORDER BY p.pinned_at DESC LIMIT 200",add);
            // Text observations are append-only. Reload the full window if pin membership changed.
            string since=null;
            if(cached!=null && rows.Select(c=>c.Id).SequenceEqual(cached.Where(c=>!c.Image && c.Pinned).Select(c=>c.Id))) {
                var prior=cached.Where(c=>!c.Image && !c.Pinned).ToList();
                if(prior.Count>0) { since=prior[0].Time; rows.AddRange(prior); }
            }
            Run(cols+"'' FROM events e"+where+" AND e.event_id NOT IN (SELECT event_id FROM clipboard_pins)"+
                (since==null?"":" AND e.observed_at_utc>?")+" ORDER BY e.observed_at_utc DESC,e.event_id DESC LIMIT "+limit,
                add,since==null?new object[0]:new object[]{since});
        } else if(!indexedOnly || fts!="") {
            // Scan the contiguous FTS content once, not a random blob lookup per historical event.
            string matches=indexedOnly?"SELECT event_id FROM content_fts WHERE content_fts MATCH ?1 ORDER BY rowid DESC LIMIT 200":
                "SELECT event_id FROM content_fts WHERE instr(lower(content),lower(?1))>0"+
                (fts==""?"":" UNION SELECT event_id FROM content_fts WHERE content_fts MATCH ?2");
            Run(cols+"p.pinned_at FROM ("+matches+") m CROSS JOIN events e USING(event_id) LEFT JOIN clipboard_pins p USING(event_id)"+
                where+" ORDER BY p.pinned_at DESC,e.observed_at_utc DESC,e.event_id DESC LIMIT 200",add,
                indexedOnly?new object[]{fts}:fts==""?new object[]{query}:new object[]{query,fts});
        }
        Run(@"SELECT i.event_id,i.observed_at_utc,'image','图片 ('||width||' × '||height||')',p.pinned_at
              FROM clipboard_images i LEFT JOIN clipboard_pins p USING(event_id)
              WHERE instr('图片('||width||'×'||height||')',?1)>0",add,query.Replace(" ","").ToLowerInvariant().Replace('x','×'));
        return rows.OrderByDescending(c=>c.Pin,StringComparer.Ordinal).ThenByDescending(c=>c.Time,StringComparer.Ordinal)
            .ThenByDescending(c=>c.Id,StringComparer.Ordinal).Take(limit).ToList();
    }
    internal byte[] Image(Card c,bool small) {
        byte[] result=small?c.Thumb:c.Png;
        if(result==null) Run("SELECT "+(small?"thumbnail":"png")+" FROM clipboard_images WHERE event_id=?",()=>result=Blob(),c.Id);
        if(result==null) throw new InvalidDataException();
        return result;
    }
    internal string Body(Card c) {
        string value=null;
        Run("SELECT b.content_text FROM events e JOIN blobs b USING(blob_id) WHERE e.event_id=?",()=>value=Text(0),c.Id);
        if(value==null) throw new InvalidDataException();
        return value;
    }
    internal bool Toggle(Card card,Lease lease) {
        string now=DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.ffffffZ");
        Run("BEGIN IMMEDIATE");
        lease.Check();
        Run("DELETE FROM clipboard_pins WHERE event_id=?",null,card.Id);
        bool pin=sqlite3_changes(db)==0;
        if(pin) {
            if(card.Png!=null) {
                if(card.Png.Length>12*1024*1024) throw new InvalidDataException();
                Run(@"INSERT OR IGNORE INTO clipboard_images(event_id,width,height,thumbnail,png,observed_at_utc)
                      VALUES(?,?,?,?,?,?)",null,card.Id,card.Width,card.Height,card.Thumb,card.Png,now);
                var remove=new List<string>(); long total=0; int count=0;
                Run(@"SELECT event_id,length(png)+length(thumbnail),pinned_at FROM clipboard_images LEFT JOIN clipboard_pins USING(event_id)
                      ORDER BY pinned_at IS NULL,observed_at_utc DESC,event_id DESC",delegate {
                    long size=long.Parse(Text(1));
                    if(Text(2)=="" && (count>=50 || total+size>120*1024*1024)) remove.Add(Text(0));
                    else total+=size;
                    count++;
                });
                if(remove.Contains(card.Id)) throw new IOException();
                foreach(string key in remove) Run("DELETE FROM clipboard_images WHERE event_id=?",null,key);
            }
            Run(@"INSERT INTO clipboard_pins SELECT ?1,?2 WHERE EXISTS(SELECT 1 FROM events WHERE event_id=?1
                  UNION ALL SELECT 1 FROM clipboard_images WHERE event_id=?1)",null,card.Id,now);
            if(sqlite3_changes(db)==0) throw new InvalidDataException();
        }
        lease.Check();
        Run("COMMIT");
        return pin;
    }
}
