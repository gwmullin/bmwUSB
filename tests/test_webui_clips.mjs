import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildClipCatalog,
  parseBmwRecordings,
  parseCompositeLayout,
  parseLegacyVideoList,
} from '../www/html/js/clips.js';

test('parseBmwRecordings handles multi-cam, skewed offsets, and paired composites', () => {
  const recordings = [
    {
      stamp: '2026-10-07_08-27-18',
      type: 'Manual',
      cameras: ['Front', 'Rear', 'Left', 'Right'],
      files: {
        Front: 'BMWClips/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Camera_Front.mp4',
        Rear: 'BMWClips/Manual/2026-10-07/2026-10-07_08-27-19_Manual_Camera_Rear.mp4',
        Left: 'BMWClips/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Camera_Left.mp4',
        Right: 'BMWClips/Manual/2026-10-07/2026-10-07_08-27-19_Manual_Camera_Right.mp4',
      },
      offsets: { Front: 0, Left: 0, Rear: 1, Right: 1 },
      durations: { Front: 15, Left: 15, Rear: 14, Right: 14 },
      duration: 15,
      composite: 'BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4',
      composite_uploaded: true,
      composite_layout: ['Front', 'Rear', null, 'Right'],
    },
    {
      stamp: '2026-10-06_18-45-00',
      type: 'Parking',
      cameras: [],
      files: {},
      offsets: {},
      durations: {},
      duration: 12,
      composite: 'BMWComposed/Parking/2026-10-06/2026-10-06_18-45-00_Parking_Composite.mp4',
      composite_uploaded: false,
    },
  ];

  const seqs = parseBmwRecordings(recordings);
  assert.equal(seqs.length, 2);

  const manual = seqs[0];
  assert.equal(manual.category, 'drive_recorder');
  assert.equal(manual.hasRaw, true);
  assert.equal(manual.compositeUploaded, true);
  assert.equal(
    manual.composedUrl,
    'BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4'
  );
  assert.deepEqual(manual.compositeLayout, ['front', 'back', null, 'right']);
  assert.equal(manual.segments[0].durationMs, 15000);
  assert.equal(manual.segments[0].angles.back.startOffsetSec, 1);
  assert.equal(
    manual.segments[0].angles.front.url,
    'recordings/BMWClips/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Camera_Front.mp4'
  );

  const orphan = seqs[1];
  assert.equal(orphan.hasRaw, false);
  assert.equal(orphan.compositeLayout, null);
  assert.equal(orphan.composedUrl, 'BMWComposed/Parking/2026-10-06/2026-10-06_18-45-00_Parking_Composite.mp4');
  assert.equal(orphan.segments[0].durationMs, 12000);
});

test('buildClipCatalog falls back to videolist.sh for 4-part BMWClips + 2s grouping + BMWComposed', () => {
  const videoListText = [
    'BMWClips/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Camera_Front.mp4',
    'BMWClips/Manual/2026-10-07/2026-10-07_08-27-19_Manual_Camera_Rear.mp4',
    'BMWClips/Theft_Attempt/2026-10-08/2026-10-08_02-10-00_Theft_Attempt_camera_LEFT.MP4',
    'BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4',
    'BMWComposed/Parking/2026-10-06/2026-10-06_18-45-00_Parking_Composite.mp4',
    'SavedClips/2026-10-05_14-20-00/2026-10-05_14-20-00-front.mp4',
    'SentryClips/2026-10-04_11-00-00/2026-10-04_11-00-00-back.mp4',
    'SentryClips/2026-10-04_11-00-00/event.json',
    'RecentClips/2026-10-03/2026-10-03_09-00-00-front.mp4',
    'RecentClips/2026-10-03/2026-10-03_09-05-00-front.mp4',
  ].join('\n');

  const catalog = buildClipCatalog({ bmwRecordings: null, videoListText });
  assert.equal(catalog.sequences.length, 6);

  const theft = catalog.sequences.find((s) => s.eventType === 'Theft_Attempt');
  assert.ok(theft);
  assert.equal(theft.eventLabel, 'Theft Attempt');
  assert.ok(theft.segments[0].angles.left);

  const manual = catalog.sequences.find((s) => s.eventType === 'Manual');
  assert.ok(manual);
  assert.ok(manual.segments[0].angles.front);
  assert.equal(manual.segments[0].angles.back.startOffsetSec, 1);
  assert.equal(
    manual.composedUrl,
    'BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4'
  );

  const orphanComp = catalog.sequences.find((s) => s.eventType === 'Parking');
  assert.ok(orphanComp);
  assert.equal(orphanComp.hasRaw, false);
  assert.ok(orphanComp.composedUrl);

  const recent = catalog.sequences.find((s) => s.category === 'continuous');
  assert.ok(recent);
  assert.equal(recent.segments.length, 2);
  assert.equal(recent.segments[1].gapBefore, true);

  const parked = catalog.sequences.find((s) => s.category === 'parked');
  assert.ok(parked);
  assert.equal(parked.eventJsonUrls.length, 1);
});

test('parseLegacyVideoList detects pillar views', () => {
  const { legacySequences } = parseLegacyVideoList(
    'SavedClips/2026-10-05_14-20-00/2026-10-05_14-20-00-left_pillar.mp4\n'
  );
  assert.equal(legacySequences.length, 1);
  assert.ok(legacySequences[0].segments[0].angles.left_pillar);
});

test('parseCompositeLayout accepts only shapes the compositor makes', () => {
  assert.deepEqual(parseCompositeLayout(['Front', 'Rear']), ['front', 'back']);
  assert.deepEqual(parseCompositeLayout(['Left']), ['left']);
  assert.equal(parseCompositeLayout(['Front', 'Rear', 'Left']), null);
  assert.equal(parseCompositeLayout([null, null]), null);
  assert.equal(parseCompositeLayout(['Sky', 'Moon']), null);
  assert.equal(parseCompositeLayout(undefined), null);
});
