"""Single-use private wx entry for the comparison. The installed Python exclusively owns evaluation."""
import json
import os
from pathlib import Path
import resource
import subprocess
import time


HERE = Path(__file__).resolve().parent
AREA = HERE.parents[2]/'.runs/native-provider-evaluation-002'
ENV = {'PATH':os.defpath, 'LANG':'C', 'LC_ALL':'C', 'PYTHONDONTWRITEBYTECODE':'1','PYTHONNOUSERSITE':'1'}
# The frozen local native check uses the user's installation and application-support paths.
for variable in ('HOME','USER'):
    if variable in os.environ:
        ENV[variable] = os.environ[variable]


def interpreter():
    data = json.loads((AREA/'common-runtime.json').read_bytes())
    return Path(data['app'])/'Contents/Resources/WorkerPython/bin/python3.11'


def launch(keys, python, *, child=None):
    """Transmit keys exactly once over stdin; direct neither pipe output nor stderr to a log."""
    data = bytearray()
    process = None
    try:
        if set(keys) != {'OpenAI','Anthropic'} or any(not isinstance(k,str) or not 8<=len(k)<=4096 for k in keys.values()):
            raise ValueError('Both dedicated keys are required.')
        data.extend(json.dumps(keys,ensure_ascii=True,separators=(',',':')).encode('ascii'))
        if len(data)>=10*1024:
            raise ValueError('The private entry is too large.')
        command=[str(python),'-I','-S','-B',str(HERE/'hosted.py'),'run']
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


def show(python):
    import wx
    app = wx.App(False)
    frame = wx.Frame(None,title='Copperpath · approved native comparison',size=(520,365))
    panel = wx.Panel(frame)
    layout = wx.BoxSizer(wx.VERTICAL)
    def label(text):
        node=wx.StaticText(panel,label=text)
        node.Wrap(472)
        layout.Add(node,0,wx.EXPAND|wx.LEFT|wx.RIGHT|wx.TOP,12)
        return node
    label('Six owned example workflows. OpenAI and Anthropic receive the displayed synthetic task facts and local tool descriptions. The comparison permits 27 attempts. Its $1.17112832 limit is inside the combined $1.30 approval.')
    fields={}
    for provider, text in [('OpenAI','OpenAI project key · model lookup and Responses'),
                           ('Anthropic','Anthropic workspace key · model lookup and Messages')]:
        label(text)
        field=wx.TextCtrl(panel,style=wx.TE_PASSWORD)
        layout.Add(field,0,wx.EXPAND|wx.LEFT|wx.RIGHT,12)
        fields[provider]=field
    state=label('Private entry expires in 90 seconds.')
    buttons=wx.BoxSizer(wx.HORIZONTAL)
    start=wx.Button(panel,label='Start approved comparison')
    cancel=wx.Button(panel,label='Cancel')
    buttons.Add(cancel,0,wx.RIGHT,8); buttons.Add(start)
    layout.Add(buttons,0,wx.ALIGN_RIGHT|wx.ALL,12)
    panel.SetSizer(layout)
    proc=None
    taken=False
    expiry=time.monotonic()+90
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
        if taken or time.monotonic()>=expiry: return
        keys={p:f.GetValue().strip() for p,f in fields.items()}
        clear()
        taken=True
        start.Disable()
        for field in fields.values(): field.Disable()
        try:
            proc=launch(keys,python)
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
    frame.Show(); frame.Raise(); frame.RequestUserAttention(wx.USER_ATTENTION_INFO)
    app.MainLoop()


if __name__=='__main__':
    import fcntl
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    python=interpreter()
    directory=AREA/'hosted'
    with (directory/'form.lock').open('rb') as form:
        fcntl.flock(form,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if (directory/'session-start.json').exists() or not (AREA/'owner-approval.json').is_file():
            raise SystemExit('An unused matching comparison approval is required.')
        probe=subprocess.run([str(python),'-I','-S','-B',str(HERE/'hosted.py'),'private-ready'],
            env=ENV,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=75)
        if probe.returncode:
            raise SystemExit('The installed comparison preflight held before private entry.')
        show(python)
