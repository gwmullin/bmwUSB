// Universal Dashcam clip catalog parser and ClipSet grouper.
// Pure ES module (no DOM dependencies) so it can be unit-tested in Node.

export const BMW_GROUP_TOLERANCE_MS = 2000;
export const DEFAULT_SEGMENT_DURATION_MS = 60000;
export const DEFAULT_BMW_DURATION_MS = 30000;

export const CATEGORY_META = {
  drive_recorder: { id: 'drive_recorder', label: 'Drive Recorder', order: 0 },
  saved: { id: 'saved', label: 'Saved', order: 1 },
  parked: { id: 'parked', label: 'Parked', order: 2 },
  continuous: { id: 'continuous', label: 'Continuous', order: 3 },
  track: { id: 'track', label: 'Track', order: 4 },
};

const BMW_CLIP_RE =
  /^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})_(.+?)_Camera_(front|rear|left|right)\.mp4$/i;
const BMW_COMPOSITE_RE =
  /^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})_(.+?)_Composite\.mp4$/i;
const STAMP_PREFIX_RE = /^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const SEQ_DATE_RE = /^\d{4}-\d{2}-\d{2}(_\d{2}-\d{2}-\d{2})?$/;

export function encodePath(relPath) {
  return String(relPath)
    .split('/')
    .filter((s) => s.length > 0)
    .map((s) => encodeURIComponent(s))
    .join('/');
}

export function parseStampMs(stamp) {
  const m = String(stamp).match(/^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})$/);
  if (!m) return NaN;
  const [, y, mo, d, h, mi, s] = m;
  return new Date(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(s)).getTime();
}

export function formatStampTime(stamp) {
  const m = String(stamp).match(/^\d{4}-\d{2}-\d{2}_(\d{2})-(\d{2})-(\d{2})$/);
  if (!m) return stamp;
  return `${m[1]}:${m[2]}:${m[3]}`;
}

export function formatEventLabel(eventType) {
  if (!eventType) return 'Recording';
  return String(eventType).replaceAll('_', ' ');
}

export function mapCameraRole(filename) {
  const bmw = filename.match(BMW_CLIP_RE);
  if (bmw) {
    const cam = bmw[4].toLowerCase();
    if (cam === 'rear') return 'back';
    return cam; // front, left, right
  }

  const lower = filename.toLowerCase();
  if (lower.includes('left_repeater')) return 'left';
  if (lower.includes('right_repeater')) return 'right';
  if (lower.includes('left_pillar')) return 'left_pillar';
  if (lower.includes('right_pillar')) return 'right_pillar';
  if (lower.includes('front')) return 'front';
  if (lower.includes('back') || lower.includes('rear')) return 'back';
  if (lower.includes('left')) return 'left';
  if (lower.includes('right')) return 'right';
  if (lower.endsWith('.mp4')) return 'front';
  return null;
}

const BMW_CAMERA_ROLES = { front: 'front', rear: 'back', left: 'left', right: 'right' };

// weblist's composite_layout (camera names row by row, null for a black
// tile) as viewer roles; null if it's missing or not a shape the
// compositor makes (1, 2 side by side, or a 2x2 grid).
export function parseCompositeLayout(layout) {
  if (!Array.isArray(layout) || ![1, 2, 4].includes(layout.length)) return null;
  const roles = layout.map((cam) =>
    cam == null ? null : BMW_CAMERA_ROLES[String(cam).toLowerCase()] ?? null
  );
  return roles.some((r) => r !== null) ? roles : null;
}

function makeBmwRecordingUrl(relPath, prefix = 'recordings/') {
  if (relPath.startsWith('BMWComposed/')) {
    return encodePath(relPath);
  }
  return encodePath(prefix + relPath);
}

export function parseBmwRecordings(recordings = []) {
  const out = [];
  for (const rec of recordings) {
    if (!rec || !rec.stamp) continue;
    const stamp = rec.stamp;
    const date = stamp.slice(0, 10);
    const time = formatStampTime(stamp);
    const eventType = rec.type || 'Manual';
    const cameras = Array.isArray(rec.cameras) ? rec.cameras : [];
    const files = rec.files || {};
    const offsets = rec.offsets || {};
    const durations = rec.durations || {};

    const angles = {};
    let maxDurationSec = 0;

    for (const cam of cameras) {
      const rel = files[cam];
      if (!rel) continue;
      const role = cam.toLowerCase() === 'rear' ? 'back' : cam.toLowerCase();
      const startOffsetSec = Number(offsets[cam] || 0);
      const durSec = durations[cam] != null ? Number(durations[cam]) : null;
      if (durSec && durSec + startOffsetSec > maxDurationSec) {
        maxDurationSec = durSec + startOffsetSec;
      }
      angles[role] = {
        role,
        url: makeBmwRecordingUrl(rel),
        filename: rel.slice(rel.lastIndexOf('/') + 1),
        startOffsetSec,
        durationSec: durSec,
      };
    }

    const durationMs = rec.duration
      ? Math.round(Number(rec.duration) * 1000)
      : maxDurationSec > 0
        ? Math.round(maxDurationSec * 1000)
        : DEFAULT_BMW_DURATION_MS;

    const composedUrl = rec.composite ? encodePath(rec.composite) : null;
    const composedFilename = rec.composite
      ? rec.composite.slice(rec.composite.lastIndexOf('/') + 1)
      : null;

    const hasRaw = Object.keys(angles).length > 0;
    if (!hasRaw && !composedUrl) continue;

    out.push({
      id: `drive_recorder:${stamp}:${eventType}`,
      category: 'drive_recorder',
      categoryLabel: CATEGORY_META.drive_recorder.label,
      sourceGroup: 'BMWClips',
      eventType,
      eventLabel: formatEventLabel(eventType),
      stamp,
      date,
      time,
      timestampMs: parseStampMs(stamp),
      hasRaw,
      composedUrl,
      composedFilename,
      compositeLayout: composedUrl ? parseCompositeLayout(rec.composite_layout) : null,
      compositeUploaded: Boolean(rec.composite_uploaded),
      telemetryUrl: rec.telemetry ? encodePath(rec.telemetry) : null,
      eventJsonUrls: [],
      thumbUrl: null,
      segments: [
        {
          index: 0,
          stamp,
          timestampMs: parseStampMs(stamp),
          durationMs,
          nominalDurationMs: durationMs,
          durationKnown: Boolean(rec.duration || maxDurationSec > 0),
          gapBefore: false,
          angles,
        },
      ],
    });
  }
  return out;
}

function pairOrCreateComposite(bmwSeqs, { stamp, eventType, url, filename }) {
  const ts = parseStampMs(stamp);
  const typeKey = String(eventType).toLowerCase();

  // Prefer pairing with an existing raw BMWClips recording of the same type within tolerance.
  for (const seq of bmwSeqs) {
    if (
      seq.eventType.toLowerCase() === typeKey &&
      Number.isFinite(ts) &&
      Number.isFinite(seq.timestampMs) &&
      Math.abs(seq.timestampMs - ts) <= BMW_GROUP_TOLERANCE_MS
    ) {
      if (!seq.composedUrl) {
        seq.composedUrl = url;
        seq.composedFilename = filename;
      }
      return;
    }
  }

  bmwSeqs.push({
    id: `drive_recorder:${stamp}:${eventType}:composite`,
    category: 'drive_recorder',
    categoryLabel: CATEGORY_META.drive_recorder.label,
    sourceGroup: 'BMWComposed',
    eventType,
    eventLabel: formatEventLabel(eventType),
    stamp,
    date: stamp.slice(0, 10),
    time: formatStampTime(stamp),
    timestampMs: ts,
    hasRaw: false,
    composedUrl: url,
    composedFilename: filename,
    compositeUploaded: false,
    eventJsonUrls: [],
    thumbUrl: null,
    segments: [
      {
        index: 0,
        stamp,
        timestampMs: ts,
        durationMs: DEFAULT_BMW_DURATION_MS,
        nominalDurationMs: DEFAULT_BMW_DURATION_MS,
        durationKnown: false,
        gapBefore: false,
        angles: {},
      },
    ],
  });
}

function buildFallbackBmwSequences(bmwRawLines, bmwComposedLines) {
  const parsedClips = [];
  for (const line of bmwRawLines) {
    const parts = line.split('/');
    const filename = parts[parts.length - 1];
    const m = filename.match(BMW_CLIP_RE);
    if (!m) continue;
    const stamp = `${m[1]}_${m[2]}`;
    const eventType = m[3];
    const cam = m[4].toLowerCase() === 'rear' ? 'back' : m[4].toLowerCase();
    parsedClips.push({
      line,
      filename,
      stamp,
      timestampMs: parseStampMs(stamp),
      eventType,
      cam,
    });
  }

  parsedClips.sort((a, b) => {
    const t = a.eventType.toLowerCase().localeCompare(b.eventType.toLowerCase());
    if (t !== 0) return t;
    if (a.timestampMs !== b.timestampMs) return a.timestampMs - b.timestampMs;
    return a.cam.localeCompare(b.cam);
  });

  const groups = [];
  const openByType = new Map();

  for (const clip of parsedClips) {
    const key = clip.eventType.toLowerCase();
    let cur = openByType.get(key);
    if (
      !cur ||
      cur.angles[clip.cam] ||
      clip.timestampMs - cur.timestampMs > BMW_GROUP_TOLERANCE_MS
    ) {
      cur = {
        eventType: clip.eventType,
        stamp: clip.stamp,
        timestampMs: clip.timestampMs,
        angles: {},
      };
      groups.push(cur);
      openByType.set(key, cur);
    }
    cur.angles[clip.cam] = {
      role: clip.cam,
      url: encodePath(`recordings/${clip.line}`),
      filename: clip.filename,
      startOffsetSec: Math.max(0, (clip.timestampMs - cur.timestampMs) / 1000),
      durationSec: null,
    };
  }

  const seqs = groups.map((g) => ({
    id: `drive_recorder:${g.stamp}:${g.eventType}`,
    category: 'drive_recorder',
    categoryLabel: CATEGORY_META.drive_recorder.label,
    sourceGroup: 'BMWClips',
    eventType: g.eventType,
    eventLabel: formatEventLabel(g.eventType),
    stamp: g.stamp,
    date: g.stamp.slice(0, 10),
    time: formatStampTime(g.stamp),
    timestampMs: g.timestampMs,
    hasRaw: true,
    composedUrl: null,
    composedFilename: null,
    compositeUploaded: false,
    eventJsonUrls: [],
    thumbUrl: null,
    segments: [
      {
        index: 0,
        stamp: g.stamp,
        timestampMs: g.timestampMs,
        durationMs: DEFAULT_BMW_DURATION_MS,
        nominalDurationMs: DEFAULT_BMW_DURATION_MS,
        durationKnown: false,
        gapBefore: false,
        angles: g.angles,
      },
    ],
  }));

  for (const line of bmwComposedLines) {
    const parts = line.split('/');
    const filename = parts[parts.length - 1];
    const m = filename.match(BMW_COMPOSITE_RE);
    const stampMatch = filename.match(STAMP_PREFIX_RE);
    if (!m && !stampMatch) continue;
    const stamp = m ? `${m[1]}_${m[2]}` : `${stampMatch[1]}_${stampMatch[2]}`;
    const eventType = m ? m[3] : parts[1] || 'Composite';
    pairOrCreateComposite(seqs, {
      stamp,
      eventType,
      url: encodePath(line),
      filename,
    });
  }

  return seqs;
}

const LEGACY_GROUP_MAP = {
  SavedClips: 'saved',
  SentryClips: 'parked',
  RecentClips: 'continuous',
  TeslaTrackMode: 'track',
};

export function parseLegacyVideoList(videoListText) {
  const lines = String(videoListText || '')
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean);

  const bmwRawLines = [];
  const bmwComposedLines = [];
  const seqMap = new Map();
  const recentJsonByDay = new Map();

  for (const line of lines) {
    const parts = line.split('/');
    const group = parts[0];

    if (group === 'BMWClips') {
      if (line.toLowerCase().endsWith('.mp4') && !line.includes('~')) {
        bmwRawLines.push(line);
      }
      continue;
    }

    if (group === 'BMWComposed') {
      if (line.toLowerCase().endsWith('.mp4')) {
        bmwComposedLines.push(line);
      }
      continue;
    }

    const category = LEGACY_GROUP_MAP[group];
    if (!category) continue;

    let seqName;
    let filename;
    if (group === 'TeslaTrackMode') {
      filename = parts.slice(1).join('/');
      if (!filename || !filename.toLowerCase().endsWith('.mp4')) continue;
      const sm = filename.match(STAMP_PREFIX_RE);
      seqName = sm ? `${sm[1]}_${sm[2]}` : filename.replace(/\.mp4$/i, '');
    } else {
      if (parts.length < 3) continue;
      seqName = parts[1];
      filename = parts.slice(2).join('/');
    }

    if (!filename || filename.includes('~') || seqName.includes('json')) {
      continue;
    }

    if (group !== 'TeslaTrackMode' && !SEQ_DATE_RE.test(seqName)) {
      continue;
    }

    const seqKey = `${group}:${seqName}`;
    let seq = seqMap.get(seqKey);
    if (!seq) {
      const date = seqName.slice(0, 10);
      const stamp = seqName.length >= 19 ? seqName.slice(0, 19) : `${date}_00-00-00`;
      seq = {
        id: seqKey,
        category,
        categoryLabel: CATEGORY_META[category].label,
        sourceGroup: group,
        eventType: CATEGORY_META[category].label,
        eventLabel: CATEGORY_META[category].label,
        stamp,
        date: DATE_RE.test(date) ? date : seqName,
        time: seqName.length >= 19 ? formatStampTime(seqName.slice(0, 19)) : '',
        timestampMs: parseStampMs(stamp),
        hasRaw: true,
        composedUrl: null,
        composedFilename: null,
        compositeUploaded: false,
        eventJsonUrls: [],
        thumbUrl: null,
        _segmentsByStamp: new Map(),
        segments: [],
      };
      seqMap.set(seqKey, seq);
    }

    const lower = filename.toLowerCase();
    if (lower.endsWith('.mp4') && lower !== 'event.mp4') {
      const role = mapCameraRole(filename);
      if (!role) continue;
      const sm = filename.match(STAMP_PREFIX_RE);
      const segStamp = sm ? `${sm[1]}_${sm[2]}` : seq.stamp;
      let seg = seq._segmentsByStamp.get(segStamp);
      if (!seg) {
        seg = {
          index: 0,
          stamp: segStamp,
          timestampMs: parseStampMs(segStamp),
          durationMs: DEFAULT_SEGMENT_DURATION_MS,
          nominalDurationMs: DEFAULT_SEGMENT_DURATION_MS,
          durationKnown: false,
          gapBefore: false,
          angles: {},
        };
        seq._segmentsByStamp.set(segStamp, seg);
      }
      seg.angles[role] = {
        role,
        url: encodePath(`recordings/${line}`),
        filename,
        startOffsetSec: 0,
        durationSec: null,
      };
    } else if (lower.includes('thumb')) {
      seq.thumbUrl = encodePath(`recordings/${line}`);
    } else if (lower.endsWith('.json')) {
      const jsonUrl = encodePath(`recordings/${line}`);
      seq.eventJsonUrls.push(jsonUrl);
      if (group === 'SentryClips') {
        const day = seqName.slice(0, 10);
        if (!recentJsonByDay.has(day)) recentJsonByDay.set(day, []);
        recentJsonByDay.get(day).push(jsonUrl);
      }
    }
  }

  const legacySequences = [];
  for (const seq of seqMap.values()) {
    const segments = Array.from(seq._segmentsByStamp.values()).sort((a, b) =>
      a.stamp.localeCompare(b.stamp)
    );
    delete seq._segmentsByStamp;
    if (segments.length === 0) continue;

    let prevTs = 0;
    segments.forEach((seg, idx) => {
      seg.index = idx;
      if (idx > 0 && Number.isFinite(seg.timestampMs) && seg.timestampMs - prevTs > 90000) {
        seg.gapBefore = true;
      }
      prevTs = seg.timestampMs;
    });

    seq.segments = segments;
    if (seq.sourceGroup === 'RecentClips' && recentJsonByDay.has(seq.date)) {
      seq.eventJsonUrls.push(...recentJsonByDay.get(seq.date));
    }
    if (seq.sourceGroup === 'RecentClips') {
      seq.timestampMs = segments[0].timestampMs;
      seq.time = `${formatStampTime(segments[0].stamp).slice(0, 5)}–${formatStampTime(
        segments[segments.length - 1].stamp
      ).slice(0, 5)}`;
    }

    legacySequences.push(seq);
  }

  return { legacySequences, bmwRawLines, bmwComposedLines };
}

export function buildClipCatalog({ bmwRecordings = null, videoListText = '' } = {}) {
  const { legacySequences, bmwRawLines, bmwComposedLines } = parseLegacyVideoList(videoListText);

  let bmwSequences;
  if (Array.isArray(bmwRecordings) && bmwRecordings.length > 0) {
    bmwSequences = parseBmwRecordings(bmwRecordings);
    // Ensure any standalone BMWComposed files reported only in videolist.sh are also surfaced.
    for (const line of bmwComposedLines) {
      const parts = line.split('/');
      const filename = parts[parts.length - 1];
      const m = filename.match(BMW_COMPOSITE_RE);
      const stampMatch = filename.match(STAMP_PREFIX_RE);
      if (!m && !stampMatch) continue;
      const stamp = m ? `${m[1]}_${m[2]}` : `${stampMatch[1]}_${stampMatch[2]}`;
      const eventType = m ? m[3] : parts[1] || 'Composite';
      pairOrCreateComposite(bmwSequences, {
        stamp,
        eventType,
        url: encodePath(line),
        filename,
      });
    }
  } else {
    bmwSequences = buildFallbackBmwSequences(bmwRawLines, bmwComposedLines);
  }

  const sequences = [...bmwSequences, ...legacySequences].sort((a, b) => {
    if (b.stamp !== a.stamp) return b.stamp.localeCompare(a.stamp);
    return a.eventLabel.localeCompare(b.eventLabel);
  });

  return {
    sequences,
    hasPillarViews: sequences.some((s) =>
      s.segments.some((seg) => seg.angles.left_pillar || seg.angles.right_pillar)
    ),
  };
}
