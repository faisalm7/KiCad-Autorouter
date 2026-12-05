"""Single-use private wx entry for the comparison. The installed Python exclusively owns evaluation."""
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import time


HERE = Path(__file__).resolve().parent
AREA = HERE.parents[2]/'.runs/native-provider-evaluation-002'
ENV = {'PATH':os.defpath, 'LANG':'C', 'LC_ALL':'C', 'PYTHONDONTWRITEBYTECODE':'1','PYTHONNOUSERSITE':'1'}
# The frozen local native check uses the user's installation and application-support paths.
for variable in ('HOME','USER'):
    if variable in os.environ:
        ENV[variable] = os.environ[variable]


def interpreter(haiku_confirmation=False):
    location = AREA/'corrected-revision-protocol' if haiku_confirmation else AREA
    data = json.loads((location/'common-runtime.json').read_bytes())
    return Path(data['app'])/'Contents/Resources/WorkerPython/bin/python3.11'


def worker_command(python, action, haiku_confirmation):
    script = 'haiku_confirmation.py' if haiku_confirmation else 'hosted.py'
    return [str(python), '-I', '-S', '-B', str(HERE/script), action]


def launch(keys, python, *, child=None, haiku_confirmation=False):
    """Transmit keys exactly once over stdin; direct neither pipe output nor stderr to a log."""
    data = bytearray()
    process = None
    try:
        if haiku_confirmation:
            if (set(keys) != {'Anthropic'} or not isinstance(keys['Anthropic'],str)
                    or not re.fullmatch(r'sk-ant-[A-Za-z0-9_-]{1,4089}', keys['Anthropic'])):
                raise ValueError('The dedicated Anthropic key is required.')
        elif set(keys) != {'OpenAI','Anthropic'} or any(not isinstance(k,str) or not 8<=len(k)<=4096 for k in keys.values()):
            raise ValueError('Both dedicated keys are required.')
        data.extend(json.dumps(keys,ensure_ascii=True,separators=(',',':')).encode('ascii'))
        if len(data)>=10*1024:
            raise ValueError('The private entry is too large.')
        command=worker_command(python, 'run', haiku_confirmation)
        process=(child or subprocess.Popen)(command,env=ENV,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,close_fds=True,start_new_session=True,shell=False)
        process.stdin.write(data)
        process.stdin.close()
        return process
    except Exception:
        if process is not None:
            if not process.stdin.closed: process.stdin.close()
            if process.poll() is None: process.terminate()
            process.wait(timeout=5)
        raise
    finally:
        keys.clear()
        data[:] = bytes(len(data))


def foreground(wx, frame):
    display = wx.Display.GetFromPoint(wx.GetMousePosition())
    area = wx.Display(0 if display == wx.NOT_FOUND else display).GetClientArea()
    width, height = frame.GetSize()
    frame.SetPosition((area.x + max(0, (area.width - width)//2), area.y + max(0, (area.height - height)//2)))
    frame.Show()
    if wx.Platform == '__WXMAC__':
        # wx raises the window inside this process. Ask AppKit to activate only this application.
        import ctypes
        kit = ctypes.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
        objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
        app = ctypes.c_void_p.in_dll(kit, 'NSApp')
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        activate = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(('objc_msgSend', objc))
        activate(app, objc.sel_registerName(b'activateIgnoringOtherApps:'), True)
    frame.Raise()
    frame.RequestUserAttention(wx.USER_ATTENTION_INFO)


def show(python, *, haiku_confirmation=False):
    import wx
    app = wx.App(False)
    title = 'Copperpath · approved Haiku confirmation' if haiku_confirmation else 'Copperpath · approved native comparison'
    frame = wx.Frame(None,title=title,size=(520,365))
    panel = wx.Panel(frame)
    layout = wx.BoxSizer(wx.VERTICAL)
    def label(text, group=layout):
        node=wx.StaticText(panel,label=text)
        node.Wrap(472)
        group.Add(node,0,wx.EXPAND|wx.LEFT|wx.RIGHT|wx.TOP,12)
        return node
    if haiku_confirmation:
        label('Claude Haiku 5.5 will receive only the owned synthetic requests, compact example facts and tool descriptions. '
              'This confirmation permits one model lookup and up to eight requests. The $0.03 total also covers two later editor requests only if this check passes.')
    else:
        label('Six owned example workflows. OpenAI and Anthropic receive the displayed synthetic task facts and local tool descriptions. The comparison permits 27 attempts. Its $1.17112832 limit is inside the combined $1.30 approval.')
    fields={}
    entry=wx.BoxSizer(wx.VERTICAL)
    layout.Add(entry,0,wx.EXPAND)
    def add_field(provider, text):
        label(text, entry)
        fields[provider]=wx.TextCtrl(panel,style=wx.TE_PASSWORD)
        entry.Add(fields[provider],0,wx.EXPAND|wx.LEFT|wx.RIGHT,12)
    if not haiku_confirmation:
        add_field('OpenAI','OpenAI project key · model lookup and Responses')
        add_field('Anthropic','Anthropic workspace key · model lookup and Messages')
    state=label('Choose Enter Anthropic key… when ready. This window waits up to 10 minutes.'
                if haiku_confirmation else 'Private entry expires in 90 seconds.')
    buttons=wx.BoxSizer(wx.HORIZONTAL)
    start=wx.Button(panel,label='Enter Anthropic key…' if haiku_confirmation else 'Start approved comparison')
    cancel=wx.Button(panel,label='Cancel')
    buttons.Add(cancel,0,wx.RIGHT,8); buttons.Add(start)
    layout.Add(buttons,0,wx.ALIGN_RIGHT|wx.ALL,12)
    panel.SetSizer(layout)
    proc=None
    taken=False
    expiry=time.monotonic()+(600 if haiku_confirmation else 90)
    stop_at=None
    timer=wx.Timer(frame)
    def clear():
        for field in fields.values(): field.ChangeValue('')
    def close(_event):
        nonlocal stop_at
        clear()
        if proc is not None and proc.poll() is None:
            if stop_at is None:
                proc.terminate()
                stop_at=time.monotonic()
            state.SetLabel('Stopping. All existing requests remain recorded.')
            cancel.Disable()
            if isinstance(_event,wx.CloseEvent) and _event.CanVeto(): _event.Veto()
        else:
            timer.Stop()
            frame.Destroy()
    def submit(_event):
        nonlocal proc,taken,expiry
        now=time.monotonic()
        if taken: return
        if now>=expiry:
            if haiku_confirmation: close(None)
            return
        if haiku_confirmation and not fields:
            add_field('Anthropic','Anthropic workspace key · model lookup and Messages')
            start.SetLabel('Start approved confirmation')
            start.Disable()
            field=fields['Anthropic']
            field.Bind(wx.EVT_TEXT, lambda _evt: start.Enable(not taken and not field.IsEmpty()))
            state.SetLabel('Enter the key in the masked field and start within 90 seconds.')
            panel.Layout()
            field.SetFocus()
            expiry=now+90
            return
        if haiku_confirmation and fields['Anthropic'].IsEmpty(): return
        keys={p:f.GetValue().strip() for p,f in fields.items()}
        clear()
        taken=True
        start.Disable()
        for field in fields.values(): field.Disable()
        try:
            proc=launch(keys,python,haiku_confirmation=haiku_confirmation)
        except Exception:
            state.SetLabel('Private entry stopped before a verified start. Check the local receipts.')
            return
        expiry=time.monotonic()+600
        state.SetLabel('Running one decision at a time. You can cancel here.')
    def tick(event):
        nonlocal proc,expiry
        if proc is not None and proc.poll() is not None:
            success=proc.wait()==0
            proc=None
            state.SetLabel('Finished. The local comparison report is ready.' if success
                           else 'Stopped. The local receipts show completed and held cases.')
            cancel.Enable(); cancel.SetLabel('Close')
            expiry=time.monotonic()+60
        elif stop_at is not None and proc is not None and time.monotonic()-stop_at>=100:
            proc.kill()  # Only the child this window created; native children have their own bounded supervisors.
        elif time.monotonic()>=expiry:
            close(event)
    start.Bind(wx.EVT_BUTTON,submit); cancel.Bind(wx.EVT_BUTTON,close)
    frame.Bind(wx.EVT_CLOSE,close); frame.Bind(wx.EVT_TIMER,tick,timer)
    timer.Start(300)
    if haiku_confirmation:
        app.SetTopWindow(frame)
        foreground(wx, frame)
        start.SetFocus()
    else:
        frame.Show(); frame.Raise(); frame.RequestUserAttention(wx.USER_ATTENTION_INFO)
    app.MainLoop()


if __name__=='__main__':
    import argparse
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--haiku-confirmation', action='store_true')
    haiku = parser.parse_args().haiku_confirmation
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    python=interpreter(haiku)
    directory=AREA.parent/'native-haiku-confirmation-001' if haiku else AREA/'hosted'
    if haiku:
        if directory.resolve(strict=True) != directory or directory.stat().st_uid != os.getuid():
            raise SystemExit('Use the prepared confirmation directory.')
        fd=os.open(directory/'form.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        form=os.fdopen(fd,'r+b')
    else:
        form=(directory/'form.lock').open('rb')
    with form:
        if haiku:
            meta=os.fstat(form.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                raise SystemExit('The local confirmation lock could not be verified.')
        fcntl.flock(form,fcntl.LOCK_EX|fcntl.LOCK_NB)
        approval=directory/'owner-decision.json' if haiku else AREA/'owner-approval.json'
        if (directory/'session-start.json').exists() or not approval.is_file():
            raise SystemExit('An unused matching comparison approval is required.')
        probe=subprocess.run(worker_command(python,'private-ready',haiku),
            env=ENV,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=75)
        if probe.returncode:
            raise SystemExit('The installed comparison preflight held before private entry.')
        show(python,haiku_confirmation=haiku)
