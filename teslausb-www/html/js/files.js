import { fetchText, formatBytes } from './api.js';

const AUDIO_EXTS = ['.mp3', '.m4a', '.flac', '.ogg', '.wav'];

export class FilesController {
  constructor(root, { confirmDialog, promptDialog }) {
    this.root = root;
    this.confirmDialog = confirmDialog;
    this.promptDialog = promptDialog;

    this.drives = [];
    this.curDriveIdx = 0;
    this.currentPath = '.';
    this.hasBoombox = false;
    this.entries = [];
    this.selectedPaths = new Set();
    this.dirTreePaths = [];
    this.draggedPaths = [];

    this.uploading = false;
    this.cancelUpload = false;
    this.activeUploadXhr = null;

    this.bindElements();
    this.bindEvents();
  }

  bindElements() {
    const q = (sel) => this.root.querySelector(sel);
    this.driveSelect = q('#filesDriveSelect');
    this.driveSingleLabel = q('#filesDriveSingle');
    this.diskUsageEl = q('#filesDiskUsage');
    this.breadcrumbsEl = q('#filesBreadcrumbs');
    this.treeEl = q('#filesTree');
    this.listEl = q('#filesList');
    this.selectAllBox = q('#filesSelectAll');
    this.dropZoneEl = q('#filesMainPane');

    this.uploadBtn = q('#filesUploadBtn');
    this.newFolderBtn = q('#filesNewFolderBtn');
    this.downloadBtn = q('#filesDownloadBtn');
    this.renameBtn = q('#filesRenameBtn');
    this.lockSoundBtn = q('#filesLockSoundBtn');
    this.deleteBtn = q('#filesDeleteBtn');
    this.refreshBtn = q('#filesRefreshBtn');
    this.errorBanner = q('#filesErrorBanner');
    this.errorMsgEl = q('#filesErrorMsg');
    this.errorDismissBtn = q('#filesErrorDismiss');

    this.audioDialog = document.getElementById('audioPlayerDialog');
    this.audioTitleEl = document.getElementById('audioDialogTitle');
    this.audioEl = document.getElementById('audioPlayerEl');

    this.uploadDialog = document.getElementById('uploadProgressDialog');
    this.uploadTitleEl = document.getElementById('uploadProgressTitle');
    this.uploadFileEl = document.getElementById('uploadProgressFile');
    this.uploadBytesEl = document.getElementById('uploadProgressBytes');
    this.uploadBarEl = document.getElementById('uploadProgressBar');
    this.uploadCancelBtn = document.getElementById('uploadCancelBtn');
  }

  bindEvents() {
    this.driveSelect.addEventListener('change', () => {
      this.curDriveIdx = Number(this.driveSelect.value) || 0;
      this.currentPath = '.';
      this.selectedPaths.clear();
      this.clearError();
      this.refresh();
    });

    this.selectAllBox.addEventListener('change', () => {
      if (this.selectAllBox.checked) {
        this.entries.forEach((e) => this.selectedPaths.add(e.fullpath));
      } else {
        this.selectedPaths.clear();
      }
      this.renderEntries();
      this.updateToolbar();
    });

    this.refreshBtn.addEventListener('click', () => this.refresh());
    this.errorDismissBtn.addEventListener('click', () => this.clearError());
    this.uploadBtn.addEventListener('click', () => this.pickFiles());
    this.newFolderBtn.addEventListener('click', () => this.handleNewFolder());
    this.downloadBtn.addEventListener('click', () => this.downloadSelected());
    this.renameBtn.addEventListener('click', () => this.handleRenameSelected());
    this.lockSoundBtn.addEventListener('click', () => this.handleMakeLockSound());
    this.deleteBtn.addEventListener('click', () => this.handleDeleteSelected());

    this.uploadCancelBtn.addEventListener('click', () => {
      this.cancelUpload = true;
      if (this.activeUploadXhr) this.activeUploadXhr.abort();
      if (this.uploadDialog.open) this.uploadDialog.close();
    });

    this.audioDialog.addEventListener('close', () => {
      this.audioEl.pause();
      this.audioEl.removeAttribute('src');
      this.audioEl.load();
    });

    // External drag-and-drop upload onto the file list pane
    this.dropZoneEl.addEventListener('dragover', (e) => {
      if (this.draggedPaths.length > 0) return;
      e.preventDefault();
      this.dropZoneEl.classList.add('is-drop-active');
    });
    this.dropZoneEl.addEventListener('dragleave', (e) => {
      if (!this.dropZoneEl.contains(e.relatedTarget)) {
        this.dropZoneEl.classList.remove('is-drop-active');
      }
    });
    this.dropZoneEl.addEventListener('drop', (e) => {
      this.dropZoneEl.classList.remove('is-drop-active');
      if (this.draggedPaths.length > 0) return;
      if (e.dataTransfer?.items?.length) {
        e.preventDefault();
        this.handleExternalUpload(this.currentPath, e.dataTransfer.items, null);
      }
    });
  }

  configure(config) {
    this.hasBoombox = config.has_boombox === 'yes';
    this.drives = [];
    if (config.has_music === 'yes') this.drives.push({ path: 'fs/Music', label: 'Music' });
    if (config.has_lightshow === 'yes') this.drives.push({ path: 'fs/LightShow', label: 'LightShow' });
    if (config.has_boombox === 'yes') this.drives.push({ path: 'fs/Boombox', label: 'Boombox' });

    if (this.drives.length === 0) return;

    this.curDriveIdx = 0;
    if (this.drives.length > 1) {
      this.driveSelect.hidden = false;
      this.driveSingleLabel.hidden = true;
      const opts = this.drives.map((d, idx) => {
        const opt = document.createElement('option');
        opt.value = String(idx);
        opt.textContent = d.label;
        return opt;
      });
      this.driveSelect.replaceChildren(...opts);
    } else {
      this.driveSelect.hidden = true;
      this.driveSingleLabel.hidden = false;
      this.driveSingleLabel.textContent = this.drives[0].label;
    }

    this.refresh();
  }

  get currentDrive() {
    return this.drives[this.curDriveIdx] || null;
  }

  showError(message) {
    this.errorMsgEl.textContent = message;
    this.errorBanner.hidden = false;
  }

  clearError() {
    this.errorBanner.hidden = true;
    this.errorMsgEl.textContent = '';
  }

  /**
   * Run a file-operation CGI script. They answer HTTP 200 with "OK" on
   * success and "FAILED" otherwise (or a 4xx for rejected paths), so the
   * body has to be checked, not just the status. Returns true on success.
   */
  async runFileAction(url, failureMessage) {
    this.clearError();
    let ok = false;
    try {
      ok = (await fetchText(url)).trim() === 'OK';
    } catch {
      ok = false;
    }
    if (!ok) this.showError(failureMessage);
    return ok;
  }

  async refresh() {
    if (!this.currentDrive) return;
    await this.loadDirectory(this.currentPath);
  }

  async loadDirectory(path) {
    const drive = this.currentDrive;
    if (!drive) return;
    this.currentPath = path || '.';
    this.selectedPaths.clear();

    try {
      const [rootText, dirText] = await Promise.all([
        this.currentPath === '.'
          ? Promise.resolve(null)
          : fetchText(`cgi-bin/ls.sh?${encodeURIComponent(drive.path)}&.`),
        fetchText(
          `cgi-bin/ls.sh?${encodeURIComponent(drive.path)}&${encodeURIComponent(this.currentPath)}`
        ),
      ]);

      const parsedDir = this.parseLsOutput(dirText, this.currentPath);
      this.entries = parsedDir.entries;
      if (parsedDir.diskStats) {
        const { free, total } = parsedDir.diskStats;
        this.diskUsageEl.textContent = `${formatBytes(free)} free of ${formatBytes(total)}`;
      }

      if (rootText !== null) {
        const parsedRoot = this.parseLsOutput(rootText, '.');
        this.dirTreePaths = parsedRoot.treeDirs;
      } else {
        this.dirTreePaths = parsedDir.treeDirs;
      }

      this.renderBreadcrumbs();
      this.renderTree();
      this.renderEntries();
      this.updateToolbar();
    } catch {
      const err = document.createElement('div');
      err.className = 'files-empty';
      err.textContent = 'Unable to read drive contents.';
      this.listEl.replaceChildren(err);
    }
  }

  parseLsOutput(text, basePath) {
    const entries = [];
    const treeDirs = new Set();
    let diskStats = null;

    const lines = String(text || '')
      .split('\n')
      .map((l) => l.trimEnd())
      .filter(Boolean);

    for (const line of lines) {
      if (line.startsWith('s:')) {
        const [, free, total] = line.split(':');
        diskStats = { free: Number(free) || 0, total: Number(total) || 0 };
      } else if (line.startsWith('D:')) {
        const p = line.slice(2).replace(/^\.\//, '');
        if (p && p !== '.') treeDirs.add(p);
      } else if (line.startsWith('d:')) {
        const raw = line.slice(2).replace(/^\.\//, '');
        if (!raw || raw === '.') continue;
        treeDirs.add(raw);
        const name = raw.slice(raw.lastIndexOf('/') + 1);
        const fullpath = basePath === '.' ? name : `${basePath}/${name}`;
        entries.push({ isDir: true, name, fullpath: raw.includes('/') ? raw : fullpath, size: 0 });
      } else if (line.startsWith('f:')) {
        const rest = line.slice(2).replace(/^\.\//, '');
        const lastColon = rest.lastIndexOf(':');
        if (lastColon <= 0) continue;
        const rawPath = rest.slice(0, lastColon);
        const size = Number(rest.slice(lastColon + 1)) || 0;
        const name = rawPath.slice(rawPath.lastIndexOf('/') + 1);
        entries.push({ isDir: false, name, fullpath: rawPath, size });
      }
    }

    entries.sort((a, b) => {
      if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
      return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
    });

    return {
      entries,
      treeDirs: Array.from(treeDirs).sort((a, b) => a.localeCompare(b)),
      diskStats,
    };
  }

  renderBreadcrumbs() {
    const drive = this.currentDrive;
    if (!drive) return;
    const nodes = [];

    const rootBtn = document.createElement('button');
    rootBtn.type = 'button';
    rootBtn.className = 'crumb-btn';
    rootBtn.textContent = drive.label;
    rootBtn.disabled = this.currentPath === '.';
    rootBtn.addEventListener('click', () => this.loadDirectory('.'));
    this.attachDropTarget(rootBtn, '.');
    nodes.push(rootBtn);

    if (this.currentPath !== '.') {
      const parts = this.currentPath.split('/');
      let acc = '';
      parts.forEach((part, idx) => {
        acc = acc ? `${acc}/${part}` : part;
        const sep = document.createElement('span');
        sep.className = 'crumb-sep';
        sep.textContent = '/';
        nodes.push(sep);

        const targetPath = acc;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'crumb-btn';
        btn.textContent = part;
        btn.disabled = idx === parts.length - 1;
        btn.addEventListener('click', () => this.loadDirectory(targetPath));
        this.attachDropTarget(btn, targetPath);
        nodes.push(btn);
      });
    }

    this.breadcrumbsEl.replaceChildren(...nodes);
  }

  renderTree() {
    const rootNode = document.createElement('ul');
    rootNode.className = 'tree-list';

    const homeBtn = document.createElement('button');
    homeBtn.type = 'button';
    homeBtn.className = 'tree-link';
    if (this.currentPath === '.') homeBtn.classList.add('is-active');
    homeBtn.textContent = `/ ${this.currentDrive.label}`;
    homeBtn.addEventListener('click', () => this.loadDirectory('.'));
    this.attachDropTarget(homeBtn, '.');
    rootNode.appendChild(homeBtn);

    for (const dirPath of this.dirTreePaths) {
      const depth = dirPath.split('/').length - 1;
      const name = dirPath.slice(dirPath.lastIndexOf('/') + 1);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'tree-link';
      if (this.currentPath === dirPath) btn.classList.add('is-active');
      btn.style.paddingInlineStart = `${0.75 + depth * 0.9}rem`;
      btn.textContent = name;
      btn.addEventListener('click', () => this.loadDirectory(dirPath));
      this.attachDropTarget(btn, dirPath);
      rootNode.appendChild(btn);
    }

    this.treeEl.replaceChildren(rootNode);
  }

  renderEntries() {
    if (this.entries.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'files-empty';
      empty.textContent = 'This folder is empty.';
      this.listEl.replaceChildren(empty);
      this.selectAllBox.checked = false;
      this.selectAllBox.indeterminate = false;
      return;
    }

    const rows = this.entries.map((entry) => {
      const row = document.createElement('div');
      row.className = 'file-row';
      const checked = this.selectedPaths.has(entry.fullpath);
      if (checked) row.classList.add('is-selected');
      row.draggable = true;

      row.addEventListener('dragstart', (e) => {
        if (this.selectedPaths.has(entry.fullpath)) {
          this.draggedPaths = Array.from(this.selectedPaths);
        } else {
          this.draggedPaths = [entry.fullpath];
        }
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/plain', entry.fullpath);
      });
      row.addEventListener('dragend', () => {
        this.draggedPaths = [];
      });

      if (entry.isDir) {
        this.attachDropTarget(row, entry.fullpath);
      }

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'file-checkbox';
      cb.checked = checked;
      cb.setAttribute('aria-label', `Select ${entry.name}`);
      cb.addEventListener('click', (e) => e.stopPropagation());
      cb.addEventListener('change', () => {
        if (cb.checked) this.selectedPaths.add(entry.fullpath);
        else this.selectedPaths.delete(entry.fullpath);
        row.classList.toggle('is-selected', cb.checked);
        this.updateToolbar();
      });

      const nameBtn = document.createElement('button');
      nameBtn.type = 'button';
      nameBtn.className = 'file-name-btn';

      const icon = document.createElement('span');
      icon.className = 'file-kind';
      icon.textContent = entry.isDir ? 'DIR' : this.isPlayable(entry.name) ? 'AUDIO' : 'FILE';

      const label = document.createElement('span');
      label.className = 'file-label';
      label.textContent = entry.name;

      nameBtn.append(icon, label);
      nameBtn.addEventListener('click', () => {
        if (entry.isDir) {
          this.loadDirectory(entry.fullpath);
        } else if (this.isPlayable(entry.name)) {
          this.openAudioPlayer(entry);
        } else {
          this.downloadEntries([entry]);
        }
      });

      const sizeSpan = document.createElement('span');
      sizeSpan.className = 'file-size';
      sizeSpan.textContent = entry.isDir ? 'Folder' : formatBytes(entry.size);

      row.append(cb, nameBtn, sizeSpan);
      return row;
    });

    this.listEl.replaceChildren(...rows);
    const selCount = this.selectedPaths.size;
    this.selectAllBox.checked = selCount > 0 && selCount === this.entries.length;
    this.selectAllBox.indeterminate = selCount > 0 && selCount < this.entries.length;
  }

  attachDropTarget(el, destDir) {
    el.addEventListener('dragover', (e) => {
      if (this.draggedPaths.length === 0) return;
      if (this.draggedPaths.some((src) => destDir === src || destDir.startsWith(`${src}/`))) {
        return;
      }
      e.preventDefault();
      el.classList.add('is-drop-active');
    });
    el.addEventListener('dragleave', () => {
      el.classList.remove('is-drop-active');
    });
    el.addEventListener('drop', async (e) => {
      el.classList.remove('is-drop-active');
      if (this.draggedPaths.length === 0) return;
      e.preventDefault();
      e.stopPropagation();
      const sources = this.draggedPaths.slice();
      this.draggedPaths = [];
      await this.moveEntries(sources, destDir);
    });
  }

  selectedEntries() {
    return this.entries.filter((e) => this.selectedPaths.has(e.fullpath));
  }

  isPlayable(name) {
    const lower = name.toLowerCase();
    return AUDIO_EXTS.some((ext) => lower.endsWith(ext));
  }

  isPotentialLockChime(entry) {
    if (!this.hasBoombox || this.currentDrive?.path !== 'fs/Boombox' || !entry || entry.isDir) {
      return false;
    }
    const lower = entry.name.toLowerCase();
    return lower.endsWith('.wav') && lower !== 'lockchime.wav' && entry.size <= 1024 * 1024;
  }

  updateToolbar() {
    const sel = this.selectedEntries();
    const count = sel.length;
    this.downloadBtn.disabled = count === 0;
    this.deleteBtn.disabled = count === 0;
    this.renameBtn.disabled = count !== 1;
    const isBoomboxDrive = this.hasBoombox && this.currentDrive?.path === 'fs/Boombox';
    const canLock = count === 1 && this.isPotentialLockChime(sel[0]);
    this.lockSoundBtn.hidden = !isBoomboxDrive;
    this.lockSoundBtn.disabled = !canLock;
  }

  openAudioPlayer(entry) {
    const drive = this.currentDrive;
    if (!drive) return;
    const encoded = `${drive.path}/${entry.fullpath}`
      .split('/')
      .map(encodeURIComponent)
      .join('/');
    this.audioTitleEl.textContent = entry.name;
    this.audioEl.src = encoded;
    this.audioDialog.showModal();
  }

  async moveEntries(sources, destDir) {
    const drive = this.currentDrive;
    if (!drive || sources.length === 0) return;
    const args = [drive.path, ...sources, destDir].map(encodeURIComponent).join('&');
    const label = sources.length === 1 ? `"${sources[0]}"` : `${sources.length} items`;
    await this.runFileAction(`cgi-bin/mv.sh?${args}`, `Could not move ${label}.`);
    await this.refresh();
  }

  async handleNewFolder() {
    const drive = this.currentDrive;
    if (!drive) return;
    const name = await this.promptDialog({
      title: 'New Folder',
      label: 'Folder name',
      defaultValue: 'New folder',
      confirmLabel: 'Create',
    });
    if (!name || !name.trim()) return;
    const clean = name.trim().replaceAll('/', '_');
    const rel = this.currentPath === '.' ? clean : `${this.currentPath}/${clean}`;
    await this.runFileAction(
      `cgi-bin/mkdir.sh?${encodeURIComponent(drive.path)}&${encodeURIComponent(rel)}`,
      `Could not create folder "${clean}". It may already exist.`
    );
    await this.refresh();
  }

  async handleRenameSelected() {
    const sel = this.selectedEntries();
    if (sel.length !== 1 || !this.currentDrive) return;
    const entry = sel[0];
    const newName = await this.promptDialog({
      title: 'Rename Item',
      label: 'New name',
      defaultValue: entry.name,
      confirmLabel: 'Rename',
    });
    if (!newName || !newName.trim() || newName.trim() === entry.name) return;
    const dirArg =
      this.currentPath === '.'
        ? this.currentDrive.path
        : `${this.currentDrive.path}/${this.currentPath}`;
    await this.runFileAction(
      `cgi-bin/mv.sh?${encodeURIComponent(dirArg)}&${encodeURIComponent(entry.name)}&${encodeURIComponent(newName.trim())}`,
      `Could not rename "${entry.name}".`
    );
    await this.refresh();
  }

  async handleMakeLockSound() {
    const sel = this.selectedEntries();
    if (sel.length !== 1 || !this.currentDrive) return;
    const entry = sel[0];
    if (!this.isPotentialLockChime(entry)) return;
    await this.runFileAction(
      `cgi-bin/cp.sh?${encodeURIComponent(this.currentDrive.path)}&${encodeURIComponent(entry.fullpath)}&LockChime.wav`,
      `Could not set "${entry.name}" as the lock sound.`
    );
    await this.refresh();
  }

  async handleDeleteSelected() {
    const sel = this.selectedEntries();
    if (sel.length === 0 || !this.currentDrive) return;
    const label =
      sel.length === 1 ? `"${sel[0].name}"` : `${sel.length} selected items`;
    const ok = await this.confirmDialog({
      title: 'Delete Files?',
      message: `Permanently delete ${label}? This cannot be undone.`,
      confirmLabel: 'Delete',
      dangerous: true,
    });
    if (!ok) return;

    const list = sel.map((e) => encodeURIComponent(e.fullpath)).join('&');
    await this.runFileAction(
      `cgi-bin/rm.sh?${encodeURIComponent(this.currentDrive.path)}&${list}`,
      `Could not delete ${label}.`
    );
    await this.refresh();
  }

  downloadSelected() {
    this.downloadEntries(this.selectedEntries());
  }

  downloadEntries(entries) {
    if (!this.currentDrive || entries.length === 0) return;
    let url;
    let downloadName;

    if (entries.length === 1 && !entries[0].isDir) {
      downloadName = entries[0].name;
      url = `cgi-bin/download.sh?${encodeURIComponent(this.currentDrive.path)}&${encodeURIComponent(entries[0].fullpath)}`;
    } else {
      const base = entries.length === 1 ? entries[0].name : 'Dashcam-USB-download';
      downloadName = `${base}.zip`;
      const rootArg =
        this.currentPath === '.'
          ? this.currentDrive.path
          : `${this.currentDrive.path}/${this.currentPath}`;
      const items = entries.map((e) => encodeURIComponent(e.name)).join('&');
      url = `cgi-bin/downloadzip.sh?${encodeURIComponent(rootArg)}&${items}`;
    }

    const a = document.createElement('a');
    a.href = url;
    a.download = downloadName;
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  pickFiles() {
    const input = document.createElement('input');
    input.type = 'file';
    input.multiple = true;
    input.addEventListener('change', () => {
      if (input.files?.length) {
        this.handleExternalUpload(this.currentPath, null, input.files);
      }
    });
    input.click();
  }

  async handleExternalUpload(destPath, dataTransferItems, fileListInput) {
    const drive = this.currentDrive;
    if (!drive) return;

    this.cancelUpload = false;
    this.uploading = true;
    this.clearError();

    const itemsToUpload = [];
    const queue = [];

    if (dataTransferItems) {
      for (const item of dataTransferItems) {
        const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
        if (entry) queue.push(entry);
      }
    } else if (fileListInput) {
      queue.push(...fileListInput);
    }

    while (queue.length > 0) {
      if (this.cancelUpload) {
        this.uploading = false;
        return;
      }
      const entry = queue.shift();
      if (entry.isDirectory) {
        const reader = entry.createReader();
        const children = await this.readAllEntries(reader);
        queue.push(...children);
      } else {
        const file =
          entry instanceof File
            ? entry
            : await new Promise((resolve, reject) => entry.file(resolve, reject));
        const relPath =
          entry instanceof File ? file.name : entry.fullPath.replace(/^\//, '');
        itemsToUpload.push({ file, relPath });
      }
    }

    if (itemsToUpload.length === 0) {
      this.uploading = false;
      return;
    }

    const totalBytes = itemsToUpload.reduce((sum, i) => sum + i.file.size, 0);
    let uploadedBefore = 0;
    const failed = [];

    this.uploadBarEl.max = Math.max(1, totalBytes);
    this.uploadBarEl.value = 0;
    this.uploadDialog.showModal();

    const destDir = destPath === '.' ? drive.path : `${drive.path}/${destPath}`;

    for (let idx = 0; idx < itemsToUpload.length; idx++) {
      if (this.cancelUpload) break;
      const { file, relPath } = itemsToUpload[idx];
      this.uploadTitleEl.textContent = `Uploading ${idx + 1} of ${itemsToUpload.length}`;
      this.uploadFileEl.textContent = relPath;

      const ok = await this.uploadSingleFile(destDir, relPath, file, (loaded) => {
        const cur = uploadedBefore + loaded;
        this.uploadBarEl.value = cur;
        this.uploadBytesEl.textContent = `${formatBytes(cur)} / ${formatBytes(totalBytes)}`;
      });
      if (!ok && !this.cancelUpload) failed.push(relPath);

      uploadedBefore += file.size;
    }

    this.uploading = false;
    this.activeUploadXhr = null;
    if (this.uploadDialog.open) this.uploadDialog.close();
    if (failed.length > 0) {
      const names = failed.slice(0, 3).map((n) => `"${n}"`).join(', ');
      const more = failed.length > 3 ? ` and ${failed.length - 3} more` : '';
      this.showError(
        `${failed.length} of ${itemsToUpload.length} file(s) failed to upload: ${names}${more}.`
      );
    }
    await this.refresh();
  }

  readAllEntries(reader) {
    return new Promise((resolve) => {
      const out = [];
      const next = () => {
        reader.readEntries(
          (batch) => {
            if (!batch.length) resolve(out);
            else {
              out.push(...batch);
              next();
            }
          },
          () => resolve(out)
        );
      };
      next();
    });
  }

  /** Resolves true if the server accepted the file, false otherwise. */
  uploadSingleFile(destDir, relPath, file, onProgress) {
    return new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      this.activeUploadXhr = xhr;
      xhr.open(
        'POST',
        `cgi-bin/upload.sh?${encodeURIComponent(destDir)}&${encodeURIComponent(relPath)}`
      );
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.upload.addEventListener('progress', (e) => {
        if (e.lengthComputable) onProgress(e.loaded);
      });
      // loadend also fires after error/abort/timeout, with status 0.
      xhr.addEventListener('loadend', () => resolve(xhr.status >= 200 && xhr.status < 300));
      xhr.send(file);
    });
  }
}
