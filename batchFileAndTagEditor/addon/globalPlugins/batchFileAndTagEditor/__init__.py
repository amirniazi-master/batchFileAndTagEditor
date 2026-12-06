import ctypes
from ctypes import wintypes
import itertools
import json
import os
import re
import subprocess
import threading
import time

import wx
import addonHandler
import globalPluginHandler
import globalVars
import gui
import scriptHandler
import tones
import ui
from logHandler import log

addonHandler.initTranslation()

SCRCAT = _("Batch File and Tag Editor")
BIN_DIR = os.path.join(os.path.dirname(__file__), "bin")
HELPER_EXE = "BatchTagHelper.exe"

AUDIO_EXTS = (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus")
_AUDIO_PATTERN = ";".join("*" + e for e in AUDIO_EXTS)
AUDIO_WILDCARD = "Audio files (%s)|%s" % (_AUDIO_PATTERN, _AUDIO_PATTERN)
RENAME_EXTS = AUDIO_EXTS + (".txt",)
_RENAME_PATTERN = ";".join("*" + e for e in RENAME_EXTS)
RENAME_WILDCARD = "Audio and text files (%s)|%s" % (_RENAME_PATTERN, _RENAME_PATTERN)


_INVALID_NAME_RX = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitizeInserted(ctrl, previous):
	"""Remove illegal file-name characters the user just typed or pasted into `ctrl`.

	Only the newly inserted text is cleaned (found by diffing against `previous`), so characters that
	were already in the field, for example a title that really contains "?", are left alone.
	Returns True if something was removed.
	"""
	val = ctrl.GetValue()
	if not _INVALID_NAME_RX.search(val):
		return False
	n = min(len(previous), len(val))
	p = 0
	while p < n and previous[p] == val[p]:
		p += 1
	q = 0
	while q < n - p and previous[-1 - q] == val[-1 - q]:
		q += 1
	end = len(val) - q
	seg = val[p:end]
	clean = _INVALID_NAME_RX.sub("", seg)
	if clean == seg:
		return False
	ctrl.ChangeValue(val[:p] + clean + val[end:])
	ctrl.SetInsertionPoint(p + len(clean))
	return True


class _GUID(ctypes.Structure):
	_fields_ = [
		("Data1", wintypes.DWORD),
		("Data2", wintypes.WORD),
		("Data3", wintypes.WORD),
		("Data4", ctypes.c_ubyte * 8),
	]

	@classmethod
	def from_string(cls, s):
		s = s.strip("{}")
		parts = s.split("-")
		d1 = int(parts[0], 16)
		d2 = int(parts[1], 16)
		d3 = int(parts[2], 16)
		tail = bytes.fromhex(parts[3] + parts[4])
		return cls(d1, d2, d3, (ctypes.c_ubyte * 8)(*tail))


_CLSID_FileOpenDialog = _GUID.from_string("{DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7}")
_IID_IFileOpenDialog = _GUID.from_string("{D57C7288-D4AD-4768-BE02-9D969532D960}")
_IID_IShellItem = _GUID.from_string("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")

_FOS_PICKFOLDERS = 0x00000020
_FOS_FORCEFILESYSTEM = 0x00000040
_FOS_PATHMUSTEXIST = 0x00000800
_SIGDN_FILESYSPATH = 0x80058000
_CLSCTX_INPROC_SERVER = 1


def _comCall(obj, index, restype, *argtypes):
	vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
	proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
	fn = proto(vtbl[index])
	return lambda *args: fn(obj, *args)


def _normPath(path):
	"""normpath, with the drive letter in upper case ('d:\\music' -> 'D:\\music')."""
	p = os.path.normpath(path)
	return p[0].upper() + p[1:] if len(p) >= 2 and p[1] == ":" else p


def _pickFolderNative(parent, title, start=""):
	"""Open the standard Windows Explorer folder picker (IFileOpenDialog with FOS_PICKFOLDERS).
	This is the exact same Explorer browser dialog used by Add Audio Files (Items view + Folder box),
	and preserves highlight position on the exited folder when navigating up."""
	ole32 = ctypes.windll.ole32
	shell32 = ctypes.windll.shell32

	ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
	ole32.CoInitializeEx.restype = ctypes.c_long
	ole32.CoCreateInstance.argtypes = [
		ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
		ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
	]
	ole32.CoCreateInstance.restype = ctypes.c_long
	ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

	shell32.SHCreateItemFromParsingName.argtypes = [
		wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
	]
	shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

	hrInit = ole32.CoInitializeEx(None, 2)
	needUninit = hrInit in (0, 1)
	dlg = ctypes.c_void_p()
	try:
		hr = ole32.CoCreateInstance(
			ctypes.byref(_CLSID_FileOpenDialog), None, _CLSCTX_INPROC_SERVER,
			ctypes.byref(_IID_IFileOpenDialog), ctypes.byref(dlg),
		)
		if hr != 0 or not dlg.value:
			raise OSError("CoCreateInstance(FileOpenDialog) failed: 0x%08x" % (hr & 0xFFFFFFFF))

		try:
			opts = wintypes.DWORD(0)
			_comCall(dlg, 10, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))(ctypes.byref(opts))
			newOpts = opts.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM | _FOS_PATHMUSTEXIST
			_comCall(dlg, 9, ctypes.c_long, wintypes.DWORD)(newOpts)
			_comCall(dlg, 17, ctypes.c_long, wintypes.LPCWSTR)(title)

			if start and os.path.isdir(start):
				startItem = ctypes.c_void_p()
				if shell32.SHCreateItemFromParsingName(
					os.path.abspath(start), None, ctypes.byref(_IID_IShellItem), ctypes.byref(startItem),
				) == 0 and startItem.value:
					try:
						_comCall(dlg, 12, ctypes.c_long, ctypes.c_void_p)(startItem)
					finally:
						_comCall(startItem, 2, wintypes.ULONG)()

			hwnd = parent.GetHandle() if parent else None
			showHr = _comCall(dlg, 3, ctypes.c_long, wintypes.HWND)(hwnd)
			if showHr != 0:
				return None

			resItem = ctypes.c_void_p()
			if _comCall(dlg, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(resItem)) != 0 or not resItem.value:
				return None
			try:
				pszPath = ctypes.c_void_p()
				if _comCall(resItem, 5, ctypes.c_long, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))(
					_SIGDN_FILESYSPATH, ctypes.byref(pszPath),
				) == 0 and pszPath.value:
					try:
						path = ctypes.wstring_at(pszPath.value)
						return _normPath(path) if path and os.path.isdir(path) else None
					finally:
						ole32.CoTaskMemFree(pszPath)
			finally:
				_comCall(resItem, 2, wintypes.ULONG)()
		finally:
			_comCall(dlg, 2, wintypes.ULONG)()
	except Exception:
		log.debugWarning("Native IFileOpenDialog folder picker failed; falling back to wx.DirDialog", exc_info=True)
		with wx.DirDialog(parent, title, defaultPath=start or "", style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST) as dd:
			if dd.ShowModal() != wx.ID_OK:
				return None
			path = dd.GetPath()
			return _normPath(path) if path and os.path.isdir(path) else None
	finally:
		if needUninit:
			ole32.CoUninitialize()
	return None


def _pickOutputFolder(parent, start=""):
	return _pickFolderNative(parent, _("Select the output folder"), start)


def _pickFolderDialog(parent, start, title, error=None):
	return _pickFolderNative(parent, title, start)


class HelperError(Exception):
	pass


class _Job:
	"""One request in flight. Events (progress messages) go to onEvent on the reader thread."""

	def __init__(self, jobId, onEvent):
		self.id = jobId
		self.onEvent = onEvent
		self.done = threading.Event()
		self.result = None
		self.error = None

	def wait(self, timeout=None):
		if not self.done.wait(timeout):
			raise HelperError("the helper did not answer in time")
		if self.error is not None:
			raise HelperError(self.error)
		return self.result


class HelperClient:
	"""Talks to BatchTagHelper.exe: one JSON object per line over stdin/stdout.

	The process is started once (at NVDA start-up) and reused, so a request costs only a pipe
	round trip, there is no per-call process start or library load.
	"""

	def __init__(self, command=None):
		self._command = command
		self._proc = None
		self._lock = threading.Lock()
		self._writeLock = threading.Lock()
		self._ids = itertools.count(1)
		self._jobs = {}

	def _exe(self):
		if self._command:
			return self._command
		path = os.path.join(BIN_DIR, HELPER_EXE)
		return [path] if os.path.isfile(path) else None

	def available(self):
		return self._exe() is not None

	def start(self):
		"""Start the helper if needed. Returns True when it is running."""
		with self._lock:
			if self._proc is not None and self._proc.poll() is None:
				return True
			cmd = self._exe()
			if cmd is None:
				return False
			try:
				proc = subprocess.Popen(
					cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
					creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
				)
			except OSError:
				log.error("Could not start %s" % HELPER_EXE, exc_info=True)
				return False
			self._proc = proc
			threading.Thread(target=self._reader, args=(proc,), daemon=True).start()
			return True

	def stop(self):
		with self._lock:
			proc, self._proc = self._proc, None
		if proc is None:
			return
		try:
			proc.stdin.close()
			proc.wait(timeout=2)
		except Exception:
			try:
				proc.kill()
			except Exception:
				pass

	def kill(self):
		"""Hard-stop the helper (a codec that ignores cancel). It restarts on the next request."""
		with self._lock:
			proc, self._proc = self._proc, None
		if proc is None:
			return
		try:
			proc.kill()
		except Exception:
			pass

	def _reader(self, proc):
		try:
			for raw in proc.stdout:
				try:
					msg = json.loads(raw.decode("utf-8", "replace"))
				except ValueError:
					continue
				if "event" in msg:
					job = self._jobs.get(msg.get("id"))
					if job is not None and job.onEvent is not None:
						try:
							job.onEvent(msg)
						except Exception:
							log.debugWarning("helper event handler failed", exc_info=True)
					continue
				job = self._jobs.pop(msg.get("id"), None)
				if job is None:
					continue
				if msg.get("ok"):
					job.result = msg
				else:
					job.error = msg.get("error") or "unknown error"
				job.done.set()
		finally:
			for jobId in list(self._jobs):
				job = self._jobs.pop(jobId, None)
				if job is not None:
					job.error = "the helper process stopped"
					job.done.set()

	def _send(self, obj):
		data = (json.dumps(obj, ensure_ascii=True) + "\n").encode("ascii")
		with self._writeLock:
			self._proc.stdin.write(data)
			self._proc.stdin.flush()

	def submit(self, cmd, onEvent=None, **args):
		if not self.start():
			raise HelperError(_("{exe} was not found in {bin}").format(exe=HELPER_EXE, bin=BIN_DIR))
		job = _Job(next(self._ids), onEvent)
		self._jobs[job.id] = job
		try:
			self._send(dict(args, id=job.id, cmd=cmd))
		except (OSError, ValueError):
			self._jobs.pop(job.id, None)
			raise HelperError("the helper process is not running")
		return job

	def call(self, cmd, timeout=30, onEvent=None, **args):
		return self.submit(cmd, onEvent, **args).wait(timeout)

	def cancel(self, job):
		try:
			self._send({"id": 0, "cmd": "cancel", "target": job.id})
		except Exception:
			pass


_helper = HelperClient()


class BatchRenamerDialog(wx.Dialog):

	def __init__(self, parent):
		super().__init__(
			parent,
			title=_("Batch file renamer"),
			style=wx.DEFAULT_DIALOG_STYLE,
		)
		self._expanded = False
		self.files = []
		self.existingLower = set()
		self.txtCache = {}
		self.lastLines = None
		self._replPrev = ""
		self._numPrev = ""
		self.resultMessage = ""
		self._shown = None

		self.browseBtn = wx.Button(self, label=_("Add Fol&der..."))
		self.addFilesBtn = wx.Button(self, label=_("&Add Files..."))
		self.folderLabel = wx.StaticText(self, label="")
		self.txtCheck = wx.CheckBox(self, label=_("Also replace text inside .&txt files"))
		self.caseCheck = wx.CheckBox(self, label=_("&Match case"))
		self.caseCheck.SetValue(True)
		self.findLabel = wx.StaticText(self, label=_("&Original word / text to find"))
		self.findCtrl = wx.TextCtrl(self)
		self.replLabel = wx.StaticText(
			self, label=_("&Replacement word / text (leave empty to delete)")
		)
		self.replCtrl = wx.TextCtrl(self)
		self.numLabel = wx.StaticText(
			self, label=_("&Numbering prefix (optional, for example 0 gives 01, 02, 03...)")
		)
		self.numCtrl = wx.TextCtrl(self)
		self.listLabel = wx.StaticText(self, label=_("&Preview"))
		self.listBox = wx.ListBox(self, style=wx.LB_EXTENDED)
		self.listBox.SetMinSize((620, 240))
		self.removeBtn = wx.Button(self, label=_("Remove &Selected"))
		self.clearBtn = wx.Button(self, label=_("Clear &List"))
		self.okBtn = wx.Button(self, wx.ID_OK, label=_("OK"))
		self.cancelBtn = wx.Button(self, wx.ID_CANCEL, label=_("Cancel"))
		self.SetEscapeId(wx.ID_CANCEL)

		self.fields = wx.BoxSizer(wx.VERTICAL)
		for w in (self.folderLabel, self.txtCheck, self.caseCheck, self.findLabel, self.findCtrl,
				self.replLabel, self.replCtrl, self.numLabel, self.numCtrl, self.listLabel):
			self.fields.Add(w, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 8)
		self.fields.Add(self.listBox, 1, wx.EXPAND | wx.ALL, 8)
		queueRow = wx.BoxSizer(wx.HORIZONTAL)
		queueRow.Add(self.removeBtn, 0, wx.RIGHT, 8)
		queueRow.Add(self.clearBtn, 0)
		self.fields.Add(queueRow, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

		self.btnSizer = wx.BoxSizer(wx.HORIZONTAL)
		self.btnSizer.Add(self.okBtn, 0, wx.ALL, 8)
		self.btnSizer.Add(self.cancelBtn, 0, wx.ALL, 8)

		self.mainSizer = wx.BoxSizer(wx.VERTICAL)
		topRow = wx.BoxSizer(wx.HORIZONTAL)
		topRow.Add(self.browseBtn, 0, wx.RIGHT, 8)
		topRow.Add(self.addFilesBtn, 0)
		self.mainSizer.Add(topRow, 0, wx.ALL, 8)
		self.mainSizer.Add(self.fields, 1, wx.EXPAND)
		self.mainSizer.Add(self.btnSizer, 0, wx.ALIGN_RIGHT)
		self.SetSizer(self.mainSizer)
		self.mainSizer.Show(self.fields, False, recursive=True)
		self.btnSizer.Show(self.okBtn, False)
		self.mainSizer.Fit(self)

		self.browseBtn.Bind(wx.EVT_BUTTON, self.onAddFolder)
		self.addFilesBtn.Bind(wx.EVT_BUTTON, self.onAddFiles)
		self.removeBtn.Bind(wx.EVT_BUTTON, self.onRemoveSelected)
		self.clearBtn.Bind(wx.EVT_BUTTON, self.onClearList)
		self.okBtn.Bind(wx.EVT_BUTTON, self.onOk)
		self.findCtrl.Bind(wx.EVT_TEXT, self.onChange)
		self.replCtrl.Bind(wx.EVT_TEXT, self.onReplChange)
		self.numCtrl.Bind(wx.EVT_TEXT, self.onNumChange)
		self.txtCheck.Bind(wx.EVT_CHECKBOX, self.onChange)
		self.caseCheck.Bind(wx.EVT_CHECKBOX, self.onChange)
		self.listBox.Bind(wx.EVT_LISTBOX, self.onPreviewNav)
		self.listBox.Bind(wx.EVT_KEY_DOWN, self.onPreviewKey)
		self.browseBtn.SetFocus()

	def onAddFolder(self, evt):
		folder = _pickFolderDialog(
			self, _startDir("batch_folder"), _("Select the folder to add"),
			_("Error: you cannot pick files here. Just pick the folder to add."),
		)
		if not folder:
			return
		_rememberDir("batch_folder", folder)
		try:
			names = sorted(
				(n for n in os.listdir(folder)
				 if os.path.splitext(n)[1].lower() in RENAME_EXTS and os.path.isfile(os.path.join(folder, n))),
				key=str.lower,
			)
		except OSError as e:
			ui.message(_("Cannot read folder: {error}").format(error=e))
			return
		if not names:
			ui.message(_("No audio or text files were found in the selected folder."))
			return
		self._addToQueue([os.path.join(folder, n) for n in names])

	def onAddFiles(self, evt):
		with wx.FileDialog(
			self, _("Select files to rename"), defaultDir=_startDir("batch_folder"),
			wildcard=RENAME_WILDCARD, style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
		) as fd:
			if fd.ShowModal() != wx.ID_OK:
				return
			paths = fd.GetPaths()
		if not paths:
			return
		_rememberDir("batch_folder", os.path.dirname(paths[0]))
		self._addToQueue(list(paths))

	def _addToQueue(self, paths):
		before = len(self.files)
		try:
			files = _helper.call("addFiles", paths=paths)["files"]
		except HelperError as e:
			ui.message(_("Cannot add files: {error}").format(error=e))
			return
		added = len(files) - before
		if added <= 0:
			ui.message(_("Those files are already in the queue."))
			return
		self._queueChanged(files)
		ui.message(_("{added} files added, {total} in the queue.").format(added=added, total=len(files)))

	def onRemoveSelected(self, evt):
		sel = sorted(self.listBox.GetSelections())
		if not sel:
			ui.message(_("No files selected."))
			return
		try:
			files = _helper.call("removeFiles", indices=sel)["files"]
		except HelperError as e:
			ui.message(_("Cannot remove files: {error}").format(error=e))
			return
		self._queueChanged(files)
		if files:
			for i in self.listBox.GetSelections():
				self.listBox.Deselect(i)
			self.listBox.SetSelection(min(sel[0], len(files) - 1))
			self.listBox.SetFocus()
		ui.message(_("{removed} removed, {total} in the queue.").format(removed=len(sel), total=len(files)))

	def onClearList(self, evt):
		try:
			files = _helper.call("clearFiles")["files"]
		except HelperError as e:
			ui.message(_("Cannot clear the queue: {error}").format(error=e))
			return
		self._queueChanged(files)
		self.addFilesBtn.SetFocus()
		ui.message(_("Queue cleared."))

	def _queueChanged(self, files):
		self.files = files
		self.lastLines = None
		self._shown = None
		if files:
			self.folderLabel.SetLabel(_("{count} files in the queue").format(count=len(files)))
		else:
			self.folderLabel.SetLabel(_("The queue is empty."))
			self.listBox.Clear()
		if self._expanded:
			self.folderLabel.Wrap(600)
			self.mainSizer.Layout()
			self.mainSizer.Fit(self)
		else:
			self._expand()
		self.refreshPreview()

	def _expand(self):
		self._expanded = True
		self.mainSizer.Show(self.fields, True, recursive=True)
		self.btnSizer.Show(self.okBtn, True)
		self.okBtn.SetDefault()
		self.folderLabel.Wrap(600)
		self.mainSizer.Layout()
		self.mainSizer.Fit(self)
		self.Layout()
		self.CentreOnScreen()
		self.findCtrl.SetFocus()

	def onChange(self, evt):
		self.refreshPreview()
		evt.Skip()

	def onReplChange(self, evt):
		if not self.txtCheck.GetValue() and _sanitizeInserted(self.replCtrl, self._replPrev):
			tones.beep(300, 120)
		self._replPrev = self.replCtrl.GetValue()
		self.onChange(evt)

	def onNumChange(self, evt):
		if _sanitizeInserted(self.numCtrl, self._numPrev):
			tones.beep(300, 120)
		self._numPrev = self.numCtrl.GetValue()
		self.onChange(evt)

	def _request(self, cmd):
		return _helper.call(
			cmd, find=self.findCtrl.GetValue(), repl=self.replCtrl.GetValue(),
			matchCase=self.caseCheck.GetValue(), doTxt=self.txtCheck.GetValue(),
			numbering=self.numCtrl.GetValue(),
		)

	def refreshPreview(self):
		if not self.files:
			return
		try:
			items = self._request("plan")["items"]
		except HelperError as e:
			log.debugWarning("plan failed: %s" % e)
			return
		lines = []
		for it in items:
			if it["status"] == "ok":
				s = it["new"]
			elif it["status"] == "invalid":
				s = _("{new} (invalid name, will be skipped)").format(new=it["new"])
			elif it["status"] == "conflict":
				s = _("{new} (name conflict, will be skipped)").format(new=it["new"])
			else:
				s = _("{old} (unchanged)").format(old=it["name"])
			if it["count"]:
				s += _(", {count} text replacements").format(count=it["count"])
			lines.append(s)
		if lines == self.lastLines:
			return
		self.lastLines = lines
		if self._shown is None or len(self._shown) != len(lines):
			keep = self.listBox.GetSelections()
			self.listBox.Set(lines)
			self._shown = list(lines)
			for i in keep:
				if i < len(lines):
					self.listBox.SetSelection(i)
			return
		self._syncWindow()

	WINDOW = 25

	def _syncWindow(self, center=None):
		lines, shown = self.lastLines, self._shown
		if not lines or shown is None or len(shown) != len(lines):
			return
		selected = self.listBox.GetSelections()
		if center is None:
			center = selected[0] if selected else 0
		changed = False
		for i in range(max(0, center - self.WINDOW), min(len(lines), center + self.WINDOW + 1)):
			if shown[i] != lines[i]:
				self.listBox.SetString(i, lines[i])
				shown[i] = lines[i]
				changed = True
		if changed:
			for i in selected:
				if not self.listBox.IsSelected(i):
					self.listBox.SetSelection(i)

	def onPreviewNav(self, evt):
		self._syncWindow(evt.GetInt())
		evt.Skip()

	def onPreviewKey(self, evt):
		n = self.listBox.GetCount()
		code = evt.GetKeyCode()
		if code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and not (evt.ShiftDown() or evt.ControlDown() or evt.AltDown()):
			self.onRemoveSelected(None)
			return
		if n:
			selected = self.listBox.GetSelections()
			cur = selected[0] if selected else 0
			if code == wx.WXK_HOME:
				self._syncWindow(0)
			elif code == wx.WXK_END:
				self._syncWindow(n - 1)
			elif code == wx.WXK_PAGEUP:
				self._syncWindow(max(0, cur - 20))
			elif code == wx.WXK_PAGEDOWN:
				self._syncWindow(min(n - 1, cur + 20))
		evt.Skip()

	def onOk(self, evt):
		if not self.files:
			ui.message(_("The queue is empty. Add a folder or files first."))
			return
		if not self.findCtrl.GetValue() and not self.numCtrl.GetValue():
			ui.message(_("Enter the text to find or a numbering prefix first."))
			self.findCtrl.SetFocus()
			return
		try:
			r = self._request("applyPlan")
		except HelperError as e:
			wx.MessageBox(str(e), _("Some operations failed"), wx.OK | wx.ICON_WARNING, self)
			return
		errors = r["errors"]
		self.resultMessage = _("{renamed} files renamed, {text} text files edited, {skipped} skipped, {failed} errors.").format(
			renamed=r["renamed"], text=r["text"], skipped=r["skipped"], failed=len(errors)
		)
		if errors:
			wx.MessageBox("\n".join(errors[:15]), _("Some operations failed"), wx.OK | wx.ICON_WARNING, self)
		self.EndModal(wx.ID_OK)


TAG_KEYS = ("title", "artist", "album", "genre", "year", "track", "comment")


def readTags(path):
	return _helper.call("readTags", path=path)["tags"]


def writeTags(path, changes):
	"""changes: {key: new string, or None to delete}."""
	_helper.call("writeTags", path=path, changes=changes)


def deleteAllTags(path):
	_helper.call("deleteAllTags", path=path)


class TagEditorDialog(wx.Dialog):

	FIELD_LABELS = (
		("title", _("&Title"), _("title")),
		("artist", _("&Artist"), _("artist")),
		("album", _("Al&bum"), _("album")),
		("genre", _("&Genre"), _("genre")),
		("year", _("&Year"), _("year")),
		("track", _("Track &number"), _("track number")),
		("comment", _("&Comment"), _("comment")),
	)

	def __init__(self, parent, paths):
		super().__init__(parent, title=_("Audio tag editor"), style=wx.DEFAULT_DIALOG_STYLE)
		self.paths = list(paths)
		self.origCache = {}
		self.edits = {}
		self.cur = -1
		self._titlePrev = ""
		self.resultMessage = ""
		names = [_("All Selected Files (Batch Mode)")] + [os.path.basename(p) for p in self.paths]

		sizer = wx.BoxSizer(wx.VERTICAL)
		self.browseBtn = wx.Button(self, label=_("Br&owse..."))
		sizer.Add(self.browseBtn, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		body = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(body, 0, wx.EXPAND)
		fileLabel = wx.StaticText(self, label=_("&Files"))
		self.fileList = wx.ListBox(self, choices=names, style=wx.LB_EXTENDED)
		self.fileList.SetMinSize((520, 150))
		self.removeBtn = wx.Button(self, label=_("Remove &Selected"))
		self.clearBtn = wx.Button(self, label=_("Clear &List"))
		body.Add(fileLabel, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		body.Add(self.fileList, 0, wx.EXPAND | wx.ALL, 8)
		queueRow = wx.BoxSizer(wx.HORIZONTAL)
		queueRow.Add(self.removeBtn, 0, wx.RIGHT, 8)
		queueRow.Add(self.clearBtn, 0)
		body.Add(queueRow, 0, wx.LEFT | wx.RIGHT, 8)
		self.hint = wx.StaticText(self, label="")
		body.Add(self.hint, 0, wx.LEFT | wx.RIGHT, 8)

		self.ctrls = {}
		for key, label, plain in self.FIELD_LABELS:
			lbl = wx.StaticText(self, label=label)
			txt = wx.TextCtrl(self)
			chk = wx.CheckBox(self, label=_("Clear / delete {field}").format(field=plain))
			row = wx.BoxSizer(wx.HORIZONTAL)
			row.Add(txt, 1, wx.EXPAND | wx.RIGHT, 8)
			row.Add(chk, 0, wx.ALIGN_CENTER_VERTICAL)
			body.Add(lbl, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
			body.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
			self.ctrls[key] = (txt, chk)

		self.renameChk = wx.CheckBox(self, label=_("&Rename files to match the title tag when saving"))
		body.Add(self.renameChk, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)

		self.delAllBtn = wx.Button(self, label=_("&Delete All Tags"))
		self.applyBtn = wx.Button(self, wx.ID_OK, label=_("&Apply / Save"))
		self.applyBtn.SetDefault()
		self.cancelBtn = wx.Button(self, wx.ID_CANCEL, label=_("Cancel"))
		self.SetEscapeId(wx.ID_CANCEL)
		btns = wx.BoxSizer(wx.HORIZONTAL)
		for b in (self.delAllBtn, self.applyBtn, self.cancelBtn):
			btns.Add(b, 0, wx.ALL, 8)
		sizer.Add(btns, 0, wx.ALIGN_RIGHT)
		self.body, self.btnSizer, self.mainSizer = body, btns, sizer
		self.SetSizer(sizer)
		sizer.Fit(self)

		self.fileList.Bind(wx.EVT_LISTBOX, self.onSelect)
		self.fileList.Bind(wx.EVT_KILL_FOCUS, self.onListLeave)
		self.fileList.Bind(wx.EVT_KEY_UP, self.onListKey)
		self.fileList.Bind(wx.EVT_KEY_DOWN, self.onListKeyDown)
		self.removeBtn.Bind(wx.EVT_BUTTON, self.onRemoveSelected)
		self.clearBtn.Bind(wx.EVT_BUTTON, self.onClearList)
		for _txt, _chk in self.ctrls.values():
			_txt.Bind(wx.EVT_SET_FOCUS, self.onFieldFocus)
		self.ctrls["title"][0].Bind(wx.EVT_TEXT, self.onTitleText)
		self.browseBtn.Bind(wx.EVT_BUTTON, self.onBrowse)
		self.delAllBtn.Bind(wx.EVT_BUTTON, self.onDeleteAll)
		self.applyBtn.Bind(wx.EVT_BUTTON, self.onApply)
		self._setHasFiles(bool(self.paths))
		if self.paths:
			self.fileList.SetSelection(0)
			self._load(0)
			self.fileList.SetFocus()
		else:
			self.browseBtn.SetFocus()

	def _setHasFiles(self, has):
		self.mainSizer.Show(self.body, has, recursive=True)
		self.btnSizer.Show(self.delAllBtn, has)
		self.btnSizer.Show(self.applyBtn, has)
		(self.applyBtn if has else self.browseBtn).SetDefault()
		self.mainSizer.Layout()
		self.mainSizer.Fit(self)
		self.Layout()
		self.CentreOnScreen()

	def _dirty(self):
		self._stash()
		for idx, vals in self.edits.items():
			base = {} if idx == 0 else self._orig(idx)
			for k, (t, c) in vals.items():
				if c or t != base.get(k, ""):
					return True
		return False

	def onBrowse(self, evt):
		with wx.FileDialog(
			self, _("Select audio files"), defaultDir=_startDir("tags"), wildcard=AUDIO_WILDCARD,
			style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
		) as fd:
			if fd.ShowModal() != wx.ID_OK:
				return
			paths = fd.GetPaths()
		if not paths:
			return
		if self.paths and self._dirty() and wx.MessageBox(
			_("Changes you have not applied will be lost. Continue?"), _("Browse"),
			wx.YES_NO | wx.ICON_QUESTION, self,
		) != wx.YES:
			return
		_rememberDir("tags", os.path.dirname(paths[0]))
		self.paths = list(paths)
		self.origCache = {}
		self.edits = {}
		self.cur = -1
		self.fileList.Set([_("All Selected Files (Batch Mode)")] + [os.path.basename(p) for p in self.paths])
		self._setHasFiles(True)
		self.fileList.SetSelection(0)
		self._load(0)
		self.fileList.SetFocus()
		ui.message(_("{count} files loaded.").format(count=len(self.paths)))

	def _orig(self, idx):
		if idx not in self.origCache:
			try:
				self.origCache[idx] = readTags(self.paths[idx - 1])
			except Exception as e:
				log.debugWarning("readTags failed", exc_info=True)
				ui.message(_("Could not read tags: {error}").format(error=e))
				self.origCache[idx] = {k: "" for k in TAG_KEYS}
		return self.origCache[idx]

	def _stash(self):
		if self.cur >= 0:
			self.edits[self.cur] = {k: (t.GetValue(), c.GetValue()) for k, (t, c) in self.ctrls.items()}

	def _load(self, idx):
		self.cur = idx
		vals = self.edits.get(idx)
		if vals is None:
			base = {} if idx == 0 else self._orig(idx)
			vals = {k: (base.get(k, ""), False) for k in TAG_KEYS}
		for k, (t, c) in self.ctrls.items():
			t.ChangeValue(vals[k][0])
			c.SetValue(vals[k][1])
		self._titlePrev = self.ctrls["title"][0].GetValue()
		self.hint.SetLabel(
			_("Batch mode: empty fields stay unchanged.") if idx == 0
			else _("Editing a single file.")
		)

	def onTitleText(self, evt):
		evt.Skip()
		ctrl = self.ctrls["title"][0]
		if self.renameChk.GetValue() and _sanitizeInserted(ctrl, self._titlePrev):
			tones.beep(300, 120)
		self._titlePrev = ctrl.GetValue()

	def _syncToSelection(self):
		"""Make the fields show the tags of the track currently selected in the Files list."""
		try:
			sel = self.fileList.GetSelections()
			if len(sel) != 1 or sel[0] == self.cur:
				return
			idx = sel[0]
			self._stash()
			self._load(idx)
		except RuntimeError:
			pass

	def onSelect(self, evt):
		self._syncToSelection()

	def onListLeave(self, evt):
		evt.Skip()
		self._syncToSelection()

	def onListKey(self, evt):
		evt.Skip()
		wx.CallAfter(self._syncToSelection)

	def onFieldFocus(self, evt):
		evt.Skip()
		self._syncToSelection()

	def onListKeyDown(self, evt):
		if evt.GetKeyCode() in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and not (
			evt.ShiftDown() or evt.ControlDown() or evt.AltDown()
		):
			self.onRemoveSelected(None)
			return
		evt.Skip()

	def onRemoveSelected(self, evt):
		self._stash()
		removed = {i for i in self.fileList.GetSelections() if i >= 1}
		if not removed:
			ui.message(_("Select the tracks to remove. The batch item cannot be removed."))
			return
		kept = [i for i in range(1, len(self.paths) + 1) if i not in removed]
		mapping = {0: 0}
		mapping.update({old: new for new, old in enumerate(kept, 1)})
		self.edits = {mapping[i]: v for i, v in self.edits.items() if i in mapping}
		self.origCache = {mapping[i]: v for i, v in self.origCache.items() if i in mapping}
		self.paths = [self.paths[i - 1] for i in kept]
		self.cur = -1
		self._rebuildList()
		if not self.paths:
			self.browseBtn.SetFocus()
			ui.message(_("{removed} removed. The queue is empty.").format(removed=len(removed)))
			return
		target = min(min(removed), len(self.paths))
		self.fileList.SetSelection(target)
		self._load(target)
		self.fileList.SetFocus()
		ui.message(_("{removed} removed, {total} in the queue.").format(removed=len(removed), total=len(self.paths)))

	def onClearList(self, evt):
		if self.paths and self._dirty() and wx.MessageBox(
			_("Changes you have not applied will be lost. Continue?"), _("Clear List"),
			wx.YES_NO | wx.ICON_QUESTION, self,
		) != wx.YES:
			return
		self.paths = []
		self.edits = {}
		self.origCache = {}
		self.cur = -1
		self._rebuildList()
		self.browseBtn.SetFocus()
		ui.message(_("Queue cleared."))

	def _rebuildList(self):
		self.fileList.Set([_("All Selected Files (Batch Mode)")] + [os.path.basename(p) for p in self.paths])
		if self.paths:
			self._setHasFiles(True)
		else:
			self._setHasFiles(False)

	def onDeleteAll(self, evt):
		selected = self.fileList.GetSelections()
		if not selected:
			return
		targets = list(range(1, len(self.paths) + 1)) if 0 in selected else list(selected)
		if wx.MessageBox(
			_("Permanently remove ALL tags from {n} file(s) now? This cannot be undone.").format(n=len(targets)),
			_("Confirm delete all tags"), wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self,
		) != wx.YES:
			return
		ok, errors = 0, []
		for idx in targets:
			try:
				deleteAllTags(self.paths[idx - 1])
				ok += 1
			except Exception as e:
				errors.append("%s: %s" % (os.path.basename(self.paths[idx - 1]), e))
			self.origCache.pop(idx, None)
			self.edits.pop(idx, None)
		self.edits.pop(0, None)
		self._load(self.cur if self.cur >= 0 else selected[0])
		if errors:
			wx.MessageBox("\n".join(errors[:15]), _("Some operations failed"), wx.OK | wx.ICON_WARNING, self)
		ui.message(_("All tags deleted from {n} files.").format(n=ok))

	def onApply(self, evt):
		self._stash()
		changes = [dict() for _p in self.paths]
		batch = self.edits.get(0)
		if batch:
			for k, (t, c) in batch.items():
				if c:
					val = None
				elif t.strip():
					val = t.strip()
				else:
					continue
				for ch in changes:
					ch[k] = val
		for idx, vals in self.edits.items():
			if idx == 0:
				continue
			orig = self._orig(idx)
			for k, (t, c) in vals.items():
				if c:
					changes[idx - 1][k] = None
				elif t != orig.get(k, ""):
					changes[idx - 1][k] = t.strip() or None
		rename = self.renameChk.GetValue()
		if rename and len(self.paths) > 1 and batch and not batch["title"][1] and batch["title"][0].strip():
			wx.MessageBox(
				_("Renaming files from the title tag needs a different title for each file. "
					"Clear the Title field in batch mode, or turn off renaming."),
				_("Cannot rename files"), wx.OK | wx.ICON_WARNING, self,
			)
			return
		todo = [(p, ch) for p, ch in zip(self.paths, changes) if ch]
		if not todo and not rename:
			ui.message(_("No changes to apply."))
			return
		ok, errors, failed = 0, [], set()
		for p, ch in todo:
			try:
				writeTags(p, ch)
				ok += 1
			except Exception as e:
				log.debugWarning("writeTags failed", exc_info=True)
				failed.add(p)
				errors.append("%s: %s" % (os.path.basename(p), e))
		renamed = 0
		if rename:
			try:
				items = _helper.call("renameFromTags", paths=[p for p in self.paths if p not in failed])["items"]
			except HelperError as e:
				errors.append(str(e))
				items = []
			for it in items:
				name = os.path.basename(it["path"])
				st = it["status"]
				if st == "renamed":
					renamed += 1
				elif st == "noTitle":
					errors.append(_("{name}: no title tag, so the file was not renamed").format(name=name))
				elif st == "exists":
					errors.append(_("{name}: a file named {new} already exists, so it was not renamed").format(
						name=name, new=it.get("name", "")))
				elif st == "error":
					errors.append("%s: %s" % (name, it.get("error", "")))
		if errors:
			wx.MessageBox("\n".join(errors[:15]), _("Some files could not be saved"), wx.OK | wx.ICON_WARNING, self)
		if not ok and not renamed:
			return
		if rename:
			self.resultMessage = _("Tags saved for {ok} files, {renamed} renamed, {failed} errors.").format(
				ok=ok, renamed=renamed, failed=len(errors))
		else:
			self.resultMessage = _("Tags saved for {ok} files, {failed} errors.").format(ok=ok, failed=len(errors))
		self.EndModal(wx.ID_OK)


CONV_EXTS = set(AUDIO_EXTS)
CONV_WILDCARD = AUDIO_WILDCARD

OUT_FORMATS = (
	("MP3", ".mp3", True),
	("WAV", ".wav", False),
	("FLAC", ".flac", False),
	("OGG", ".ogg", True),
	("M4A (AAC)", ".m4a", True),
	("OPUS", ".opus", True),
)
BITRATES = (
	(_("Original / Auto"), None), ("64 kbps", 64), ("96 kbps", 96), ("128 kbps", 128),
	("192 kbps", 192), ("256 kbps", 256), ("320 kbps", 320),
)
CHANNELS = ((_("Keep Original"), None), (_("Mono (1 channel)"), 1), (_("Stereo (2 channels)"), 2))
SAMPLE_RATES = (
	(_("Keep Original"), None), ("8000 Hz", 8000), ("16000 Hz", 16000), ("22050 Hz", 22050),
	("44100 Hz", 44100), ("48000 Hz", 48000), ("96000 Hz", 96000),
)


def _downloadDir():
	"""Folder for the add-on's settings (inside NVDA's configuration folder)."""
	return os.path.join(globalVars.appArgs.configPath, "batchFileAndTagEditor")


LOCK_TO_ROOT = True

_state = None


def _stateFile():
	return os.path.join(_downloadDir(), "settings.json")


def _loadState():
	global _state
	if _state is None:
		try:
			with open(_stateFile(), "r", encoding="utf-8") as f:
				data = json.load(f)
			_state = data if isinstance(data, dict) else {}
		except Exception:
			_state = {}
	return _state


def _rememberDir(key, path):
	"""Persist the last used directory for a dialog purpose (survives NVDA restarts)."""
	if not path or not os.path.isdir(path):
		return
	state = _loadState()
	state[key] = path
	state["last"] = path
	try:
		os.makedirs(_downloadDir(), exist_ok=True)
		with open(_stateFile(), "w", encoding="utf-8") as f:
			json.dump(state, f, ensure_ascii=False)
	except Exception:
		log.debugWarning("Could not save add-on settings", exc_info=True)


def _withinRoot(path, root):
	try:
		p = os.path.normcase(os.path.abspath(path))
		r = os.path.normcase(os.path.abspath(root))
		return os.path.commonpath([p, r]) == r
	except ValueError:
		return False


def _startDir(key, root=None, shared=True):
	"""Directory a file/folder dialog should open in: the one remembered for `key`, else (shared)
	the last folder used in any picker. Never above `root`, walking up only to the nearest
	existing folder and never past the drive root."""
	state = _loadState()
	d = state.get(key, "") or (state.get("last", "") if shared else "") or ""
	if root and (not d or not _withinRoot(d, root)):
		d = root
	while d and not os.path.isdir(d):
		parent = os.path.dirname(d)
		if parent == d:
			return ""
		if root and not _withinRoot(parent, root):
			return root if os.path.isdir(root) else ""
		d = parent
	return d


def _fmtDuration(seconds):
	s = int(round(seconds))
	return "%02d:%02d" % (s // 60, s % 60)


def _channelsLabel(n):
	if n == 1:
		return _("Mono")
	if n == 2:
		return _("Stereo")
	return _("{n} channels").format(n=n)


def _audioDetails(path):
	"""Spoken details for one file: 'MP3, 320 kbps, 44100 Hz, Stereo, 03:45'.

	Called on demand for the track the user lands on, never for the whole queue.
	"""
	ext = os.path.splitext(path)[1].lower()
	try:
		d = _helper.call("describe", path=path)
	except Exception:
		d = {}
	parts = []
	if d.get("label"):
		parts.append(d["label"])
		if d.get("lossless"):
			parts.append(_("Lossless"))
		elif d.get("bitrate"):
			parts.append("%d kbps" % d["bitrate"])
		if d.get("rate"):
			parts.append("%d Hz" % d["rate"])
		if d.get("channels"):
			parts.append(_channelsLabel(d["channels"]))
		if d.get("seconds") is not None:
			parts.append(_fmtDuration(d["seconds"]))
	elif ext:
		parts = [ext[1:].upper()]
	return ", ".join(parts)


class ConverterDialog(wx.Dialog):

	def __init__(self, parent):
		super().__init__(parent, title=_("Batch audio converter"), style=wx.DEFAULT_DIALOG_STYLE)
		self.files = []
		self._details = {}
		self._detailTimer = None
		self._detailTarget = None
		self.root = None
		self.outDir = ""
		self.outDirChosen = False
		self.resultMessage = ""
		self._cancel = threading.Event()
		self._job = None
		self._running = False
		self._closed = False
		self._populated = False
		self._edge = None
		self._convTotal = 0
		self._pendingPct = None
		self._pctScheduled = False
		self._runId = 0
		self._lastSpoke = 0.0

		self.addBtn = wx.Button(self, label=_("&Add Audio Files..."))
		self.addFolderBtn = wx.Button(self, label=_("Add Fol&der..."))
		self.queueLabel = wx.StaticText(self, label=_("&Queued files"))
		self.listBox = wx.ListBox(self, style=wx.LB_EXTENDED)
		self.listBox.SetMinSize((640, 160))
		self.removeBtn = wx.Button(self, label=_("&Remove Selected"))
		self.clearBtn = wx.Button(self, label=_("Clear &List"))

		def choice(label, items):
			lbl = wx.StaticText(self, label=label)
			c = wx.Choice(self, choices=[i[0] for i in items])
			c.SetSelection(0)
			return lbl, c

		fmtLbl, self.fmtChoice = choice(_("Target &format"), OUT_FORMATS)
		brLbl, self.bitrateChoice = choice(_("&Bitrate"), BITRATES)
		chLbl, self.chanChoice = choice(_("Audio &channels"), CHANNELS)
		srLbl, self.rateChoice = choice(_("&Sample rate"), SAMPLE_RATES)
		outLbl = wx.StaticText(self, label=_("&Output folder"))
		self.outText = wx.TextCtrl(self, style=wx.TE_READONLY)
		self.browseBtn = wx.Button(self, label=_("Bro&wse Output Folder..."))
		self.preserveChk = wx.CheckBox(self, label=_("&Preserve metadata/tags"))
		self.preserveChk.SetValue(True)
		self.overwriteChk = wx.CheckBox(self, label=_("Overwrit&e existing files"))
		statusLbl = wx.StaticText(self, label=_("Conversion &progress"))
		self.statusText = wx.TextCtrl(self, style=wx.TE_READONLY)
		self.gauge = wx.Gauge(self, range=100)
		self.convertBtn = wx.Button(self, label=_("&Convert"))
		self.cancelBtn = wx.Button(self, wx.ID_CANCEL, label=_("Cancel"))
		self.SetEscapeId(wx.ID_CANCEL)

		self.mainSizer = wx.BoxSizer(wx.VERTICAL)
		addRow = wx.BoxSizer(wx.HORIZONTAL)
		addRow.Add(self.addBtn, 0, wx.RIGHT, 8)
		addRow.Add(self.addFolderBtn, 0)
		self.mainSizer.Add(addRow, 0, wx.ALL, 8)

		self.detail = wx.BoxSizer(wx.VERTICAL)
		self.detail.Add(self.queueLabel, 0, wx.LEFT | wx.RIGHT, 8)
		self.detail.Add(self.listBox, 1, wx.EXPAND | wx.ALL, 8)
		qRow = wx.BoxSizer(wx.HORIZONTAL)
		qRow.Add(self.removeBtn, 0, wx.RIGHT, 8)
		qRow.Add(self.clearBtn, 0)
		self.detail.Add(qRow, 0, wx.LEFT | wx.RIGHT, 8)
		for lbl, c in ((fmtLbl, self.fmtChoice), (brLbl, self.bitrateChoice),
					   (chLbl, self.chanChoice), (srLbl, self.rateChoice)):
			self.detail.Add(lbl, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
			self.detail.Add(c, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
		self.detail.Add(outLbl, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		self.detail.Add(self.outText, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
		for w in (self.browseBtn, self.preserveChk, self.overwriteChk):
			self.detail.Add(w, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		self.detail.Add(statusLbl, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		self.detail.Add(self.statusText, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
		self.detail.Add(self.gauge, 0, wx.EXPAND | wx.ALL, 8)
		self.mainSizer.Add(self.detail, 1, wx.EXPAND)

		self.btns = wx.BoxSizer(wx.HORIZONTAL)
		self.btns.Add(self.convertBtn, 0, wx.ALL, 8)
		self.btns.Add(self.cancelBtn, 0, wx.ALL, 8)
		self.mainSizer.Add(self.btns, 0, wx.ALIGN_RIGHT)
		self.SetSizer(self.mainSizer)
		self.mainSizer.Show(self.detail, False, recursive=True)
		self.btns.Show(self.convertBtn, False)
		self.mainSizer.Fit(self)

		self._inputs = [
			self.addBtn, self.addFolderBtn, self.listBox, self.removeBtn, self.clearBtn, self.fmtChoice,
			self.bitrateChoice, self.chanChoice, self.rateChoice, self.outText, self.browseBtn,
			self.preserveChk, self.overwriteChk, self.convertBtn,
		]
		self.addBtn.Bind(wx.EVT_BUTTON, self.onAddFiles)
		self.addFolderBtn.Bind(wx.EVT_BUTTON, self.onAddFolder)
		self.removeBtn.Bind(wx.EVT_BUTTON, self.onRemove)
		self.clearBtn.Bind(wx.EVT_BUTTON, self.onClear)
		self.browseBtn.Bind(wx.EVT_BUTTON, self.onBrowseOut)
		self.fmtChoice.Bind(wx.EVT_CHOICE, lambda e: self._applyBitrateState())
		self.listBox.Bind(wx.EVT_LISTBOX, self.onItemChanged)
		self.listBox.Bind(wx.EVT_KEY_DOWN, self.onListKeyDown)
		self.listBox.Bind(wx.EVT_SET_FOCUS, self.onListFocus)
		self.convertBtn.Bind(wx.EVT_BUTTON, self.onConvert)
		self.cancelBtn.Bind(wx.EVT_BUTTON, self.onCancel)
		self.Bind(wx.EVT_CLOSE, self.onClose)
		self._applyBitrateState()
		self.addBtn.SetFocus()

	def _refreshLayout(self):
		populated = bool(self.files)
		if populated == self._populated:
			return
		self._populated = populated
		self.mainSizer.Show(self.detail, populated, recursive=True)
		self.btns.Show(self.convertBtn, populated)
		if populated:
			self.convertBtn.SetDefault()
		self.mainSizer.Layout()
		self.mainSizer.Fit(self)
		self.Layout()
		self.CentreOnScreen()

	def _applyBitrateState(self):
		self.bitrateChoice.Enable(OUT_FORMATS[self.fmtChoice.GetSelection()][2])

	def _updateOutDefault(self):
		if self.outDirChosen:
			return
		self.outDir = os.path.join(os.path.dirname(self.files[0]), "Converted") if self.files else ""
		self.outText.SetValue(self.outDir)

	def _filterByRoot(self, paths, anchor):
		"""Keep picks inside the root folder established by the first selection."""
		if not LOCK_TO_ROOT:
			return paths
		if self.root is None:
			self.root = anchor
			return paths
		ok = [p for p in paths if _withinRoot(p, self.root)]
		if len(ok) < len(paths):
			ui.message(_("{n} items outside the root folder {root} were skipped.").format(
				n=len(paths) - len(ok), root=self.root))
		return ok

	def _addPaths(self, paths):
		self._edge = None
		known = {os.path.normcase(p) for p in self.files}
		wasEmpty = not self.files
		added = 0
		names = []
		for p in paths:
			key = os.path.normcase(p)
			if key in known:
				continue
			known.add(key)
			self.files.append(p)
			names.append(os.path.basename(p))
			added += 1
		if names:
			self.listBox.Freeze()
			try:
				self.listBox.AppendItems(names)
			finally:
				self.listBox.Thaw()
		if not self.files:
			self.root = None
			return
		self._updateOutDefault()
		self._refreshLayout()
		msg = _("{added} files added, {total} in the queue.").format(added=added, total=len(self.files))
		if wasEmpty:
			self.listBox.SetSelection(0)
			self.listBox.SetFocus()
			wx.CallLater(500, ui.message, msg)
			self._scheduleDetails(0, delay=1300)
		else:
			ui.message(msg)

	def onAddFiles(self, evt):
		with wx.FileDialog(
			self, _("Select audio files to convert"), defaultDir=_startDir("convert_files", self.root),
			wildcard=CONV_WILDCARD, style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
		) as fd:
			if fd.ShowModal() != wx.ID_OK:
				return
			paths = fd.GetPaths()
		if not paths:
			return
		_rememberDir("convert_files", os.path.dirname(paths[0]))
		paths = self._filterByRoot(paths, os.path.dirname(paths[0]))
		if paths:
			self._addPaths(paths)

	def onAddFolder(self, evt):
		folder = _pickFolderNative(self, _("Select a folder of audio files to convert"), _startDir("convert_files", self.root))
		if not folder:
			return
		_rememberDir("convert_files", folder)
		try:
			names = sorted(
				(n for n in os.listdir(folder)
				 if os.path.splitext(n)[1].lower() in CONV_EXTS and os.path.isfile(os.path.join(folder, n))),
				key=str.lower,
			)
		except OSError as e:
			ui.message(_("Cannot read folder: {error}").format(error=e))
			return
		if not names:
			ui.message(_("No audio files were found in the selected folder."))
			return
		paths = self._filterByRoot([os.path.join(folder, n) for n in names], folder)
		if paths:
			self._addPaths(paths)

	def _afterShrink(self):
		if not self.files:
			self.root = None
			self.outDirChosen = False
			self.addBtn.SetFocus()
		self._updateOutDefault()
		self._refreshLayout()

	DETAIL_DELAY_MS = 150

	def onItemChanged(self, evt):
		evt.Skip()
		try:
			if evt.IsSelection():
				self._edge = None
				self._scheduleDetails(evt.GetInt())
		except Exception:
			log.debugWarning("item changed handler failed", exc_info=True)

	def onListKeyDown(self, evt):
		try:
			code = evt.GetKeyCode()
			plain = not (evt.ShiftDown() or evt.ControlDown() or evt.AltDown())
			if self._running:
				evt.Skip()
				return
			if code == ord('A') and evt.ControlDown() and not evt.AltDown() and not evt.ShiftDown():
				self._selectAll()
				return
			if code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and plain:
				self._removeFromKey()
				return
			if code in (wx.WXK_UP, wx.WXK_DOWN) and plain:
				sel = self.listBox.GetSelections()
				count = self.listBox.GetCount()
				if len(sel) == 1 and count:
					i = sel[0]
					edge = "top" if (code == wx.WXK_UP and i == 0) else (
						"bottom" if (code == wx.WXK_DOWN and i == count - 1) else None)
					if edge:
						if self._edge != edge:
							self._edge = edge
							ui.message(self.listBox.GetString(i))
							self._scheduleDetails(i, delay=300)
						return
		except Exception:
			log.debugWarning("list key handler failed", exc_info=True)
		evt.Skip()

	def _selectAll(self):
		count = self.listBox.GetCount()
		if not count:
			ui.message(_("The queue is empty."))
			return
		done = False
		try:
			ctypes.windll.user32.SendMessageW(self.listBox.GetHandle(), 0x0185, 1, -1)
			done = len(self.listBox.GetSelections()) == count
		except Exception:
			log.debugWarning("select-all message failed", exc_info=True)
		if not done:
			for k in range(count):
				self.listBox.SetSelection(k)
		total = len(self.listBox.GetSelections())
		msg = _("Selected 1 file.") if total == 1 else _("Selected {count} files.").format(count=total)
		wx.CallLater(250, ui.message, msg)

	def _removeFromKey(self):
		if not self.listBox.GetSelections():
			return
		self.onRemove(None)
		sel = self.listBox.GetSelections()
		if sel and sel[0] < len(self.files):
			wx.CallLater(900, self._speakCurrent)

	def _speakCurrent(self):
		if self._closed or self._running:
			return
		sel = self.listBox.GetSelections()
		if sel:
			ui.message(self.listBox.GetString(sel[0]))
			self._scheduleDetails(sel[0], delay=300)

	def onListFocus(self, evt):
		evt.Skip()
		sel = self.listBox.GetSelections()
		if sel:
			self._scheduleDetails(sel[0], delay=700)

	def _scheduleDetails(self, index, delay=None):
		if self._closed or index < 0 or index >= len(self.files):
			return
		self._detailTarget = self.files[index]
		if self._detailTimer is not None:
			self._detailTimer.Stop()
		self._detailTimer = wx.CallLater(
			self.DETAIL_DELAY_MS if delay is None else delay, self._fetchDetails, self._detailTarget
		)

	def _fetchDetails(self, path):
		if self._closed or path != self._detailTarget:
			return
		key = os.path.normcase(path)
		cached = self._details.get(key)
		if cached is not None:
			self._speakDetails(path, cached)
			return
		threading.Thread(target=self._detailWorker, args=(path,), daemon=True).start()

	def _detailWorker(self, path):
		text = _audioDetails(path)
		wx.CallAfter(self._detailsReady, path, text)

	def _detailsReady(self, path, text):
		if self._closed:
			return
		self._details[os.path.normcase(path)] = text
		self._speakDetails(path, text)

	def _speakDetails(self, path, text):
		if text and path == self._detailTarget:
			ui.message(text)

	def onRemove(self, evt):
		sel = sorted(self.listBox.GetSelections(), reverse=True)
		if not sel:
			ui.message(_("No files selected."))
			return
		self._edge = None
		for i in sel:
			self.listBox.Delete(i)
			self._details.pop(os.path.normcase(self.files[i]), None)
			del self.files[i]
		n = self.listBox.GetCount()
		if n:
			self.listBox.SetSelection(min(sel[-1], n - 1))
			self.listBox.SetFocus()
		self._afterShrink()
		ui.message(_("{removed} removed, {total} in the queue.").format(removed=len(sel), total=len(self.files)))

	def onClear(self, evt):
		self.listBox.Clear()
		self.files = []
		self._edge = None
		self._details.clear()
		self._detailTarget = None
		self._afterShrink()
		ui.message(_("Queue cleared."))

	def onBrowseOut(self, evt):
		start = _startDir("convert_output", shared=False) or _startDir("convert_files", self.root)
		folder = _pickOutputFolder(self, start or "")
		if not folder:
			return
		self.outDir = folder
		_rememberDir("convert_output", self.outDir)
		self.outDirChosen = True
		self.outText.SetValue(self.outDir)

	def _setRunning(self, running):
		self._running = running
		for w in self._inputs:
			w.Enable(not running)
		if running:
			self.cancelBtn.SetFocus()
		else:
			self._applyBitrateState()
			self.convertBtn.SetFocus()

	def _requestCancel(self):
		self._cancel.set()
		job = self._job
		if job is not None:
			_helper.cancel(job)
		wx.CallLater(12000, self._forceCancel, self._runId)

	def _forceCancel(self, runId):
		if self._running and not self._closed and runId == self._runId and self._cancel.is_set():
			log.debugWarning("conversion did not stop after cancel; restarting the helper")
			_helper.kill()

	def _stopDetailTimer(self):
		if self._detailTimer is not None:
			self._detailTimer.Stop()
			self._detailTimer = None

	def onCancel(self, evt):
		if self._running:
			if self._cancel.is_set():
				_helper.kill()
				ui.message(_("Stopping..."))
				return
			self._requestCancel()
			ui.message(_("Cancelling..."))
			return
		self._stopDetailTimer()
		self._closed = True
		self.EndModal(wx.ID_CANCEL)

	def onClose(self, evt):
		if self._running and evt.CanVeto():
			if self._cancel.is_set():
				_helper.kill()
				self._stopDetailTimer()
				self._closed = True
				evt.Skip()
				return
			self._requestCancel()
			ui.message(_("Cancelling..."))
			evt.Veto()
			return
		self._stopDetailTimer()
		self._closed = True
		evt.Skip()

	def onConvert(self, evt):
		if self._running:
			return
		if not self.files:
			ui.message(_("Add at least one audio file first."))
			self.addBtn.SetFocus()
			return
		if not self.outDir:
			ui.message(_("Choose an output folder first."))
			self.browseBtn.SetFocus()
			return
		label, ext, lossy = OUT_FORMATS[self.fmtChoice.GetSelection()]
		req = {
			"files": list(self.files), "outDir": self.outDir, "ext": ext,
			"bitrate": BITRATES[self.bitrateChoice.GetSelection()][1] if lossy else None,
			"channels": CHANNELS[self.chanChoice.GetSelection()][1],
			"rate": SAMPLE_RATES[self.rateChoice.GetSelection()][1],
			"meta": self.preserveChk.GetValue(),
			"overwrite": self.overwriteChk.GetValue(),
		}
		self._cancel.clear()
		self._convTotal = len(self.files)
		self._lastSpoke = 0.0
		self.gauge.SetRange(100)
		self.gauge.SetValue(0)
		self._setStatus(_("Starting..."))
		self._runId += 1
		self._setRunning(True)
		t = threading.Thread(target=self._worker, args=(req,), daemon=True)
		t.start()

	def _worker(self, req):
		def onEvent(msg):
			if msg.get("event") == "progress":
				wx.CallAfter(self._onProgress, msg["i"], msg["total"])
			elif msg.get("event") == "filePercent":
				self._pendingPct = (msg["i"], msg["total"], msg["pct"])
				if not self._pctScheduled:
					self._pctScheduled = True
					wx.CallAfter(self._flushPercent)
			elif msg.get("event") == "fileDone":
				wx.CallAfter(self._onFileDone, msg["i"])

		try:
			job = _helper.submit("convert", onEvent, **req)
			self._job = job
			if self._cancel.is_set():
				_helper.cancel(job)
			r = job.wait(None)
		except Exception as e:
			log.debugWarning("conversion failed", exc_info=True)
			if self._cancel.is_set():
				wx.CallAfter(self._onFinished, 0, 0, 0, [], True)
			else:
				wx.CallAfter(self._onFinished, 0, len(req["files"]), 0, [str(e)], False)
			return
		finally:
			self._job = None
		wx.CallAfter(
			self._onFinished, r["converted"], r["failed"], r["skipped"], r["errors"], r["cancelled"]
		)

	def _setProgress(self, i, total, pct):
		overall = max(0, min(100, int(((i - 1) + pct / 100.0) / max(total, 1) * 100)))
		self.gauge.SetValue(overall)
		self._setStatus(
			_("File {i} of {n}: {pct}%. Whole project: {overall}%.").format(i=i, n=total, pct=pct, overall=overall))
		self.SetTitle(_("Batch audio converter") + " - %d%%" % overall)
		return overall

	def _setStatus(self, text):
		if self.statusText.GetValue() == text:
			return
		pos = self.statusText.GetInsertionPoint()
		self.statusText.ChangeValue(text)
		self.statusText.SetInsertionPoint(min(pos, len(text)))

	def _flushPercent(self):
		self._pctScheduled = False
		p = self._pendingPct
		if p is not None:
			self._onFilePercent(*p)

	def _onProgress(self, i, total):
		if self._closed:
			return
		self._setProgress(i, total, 0)
		ui.message(_("Converting file {i} of {n}...").format(i=i, n=total))
		self._lastSpoke = time.monotonic()

	def _onFilePercent(self, i, total, pct):
		if self._closed or not self._running:
			return
		overall = self._setProgress(i, total, pct)
		now = time.monotonic()
		if now - self._lastSpoke >= 4:
			self._lastSpoke = now
			ui.message(_("{pct}%, whole project {overall}%").format(pct=pct, overall=overall))

	def _onFileDone(self, i):
		if self._closed or not self._running or self._cancel.is_set():
			return
		self._pendingPct = None
		total = max(self._convTotal, 1)
		self.gauge.SetValue(min(100, int(i * 100 / total)))
		self._setStatus(
			_("File {i} of {n}: 100%. Whole project: {overall}%.").format(i=i, n=total, overall=min(100, int(i * 100 / total))))

	def _onFinished(self, ok, failed, skipped, errors, cancelled):
		if self._closed:
			return
		self._setRunning(False)
		self.SetTitle(_("Batch audio converter"))
		if cancelled:
			msg = _("Conversion cancelled: {ok} succeeded, {failed} failed.").format(ok=ok, failed=failed)
		else:
			msg = _("Conversion complete: {ok} succeeded, {failed} failed, {skipped} skipped.").format(
				ok=ok, failed=failed, skipped=skipped
			)
			tones.beep(880, 150)
			self.gauge.SetValue(100)
		self._setStatus(msg)
		ui.message(msg)
		if errors:
			gui.messageBox("\n".join(errors[:15]), _("Some files could not be converted"), wx.OK | wx.ICON_WARNING, self)


class GlobalPlugin(globalPluginHandler.GlobalPlugin):

	scriptCategory = SCRCAT

	def __init__(self):
		super().__init__()
		self._busy = False
		threading.Thread(target=_helper.start, daemon=True).start()

	def terminate(self):
		_helper.stop()
		super().terminate()

	@scriptHandler.script(
		description=_("Opens the batch file renamer"),
		category=SCRCAT,
	)
	def script_batchFindReplace(self, gesture):
		wx.CallAfter(self._run, "batch")

	@scriptHandler.script(
		description=_("Opens the audio tag editor for single or multiple files"),
		category=SCRCAT,
	)
	def script_tagEditor(self, gesture):
		wx.CallAfter(self._run, "tags")

	@scriptHandler.script(
		description=_("Opens the batch audio converter"),
		category=SCRCAT,
	)
	def script_audioConverter(self, gesture):
		wx.CallAfter(self._run, "convert")

	def _run(self, mode):
		if self._busy:
			ui.message(_("A Batch File and Tag Editor window is already open."))
			return
		if not _helper.start():
			ui.message(_("{exe} was not found. Reinstall the add-on or place it in {bin}").format(
				exe=HELPER_EXE, bin=BIN_DIR))
			return
		self._busy = True
		msg = ""
		gui.mainFrame.prePopup()
		try:
			if mode == "batch":
				dlg = BatchRenamerDialog(gui.mainFrame)
			elif mode == "convert":
				dlg = ConverterDialog(gui.mainFrame)
			else:
				dlg = TagEditorDialog(gui.mainFrame, [])
			dlg.CentreOnScreen()
			try:
				dlg.ShowModal()
				msg = dlg.resultMessage
			finally:
				dlg.Destroy()
		except Exception:
			log.error("Batch File and Tag Editor failed", exc_info=True)
			msg = _("An error occurred. See the NVDA log for details.")
		finally:
			gui.mainFrame.postPopup()
			self._busy = False
		if msg:
			wx.CallLater(400, ui.message, msg)