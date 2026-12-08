const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { mkdir, readFile, rename, writeFile } = require('node:fs/promises');
const { join } = require('node:path');
const { performance } = require('node:perf_hooks');
const { test } = require('node:test');
const { setTimeout: delay } = require('node:timers/promises');

const durationMs = 155_000;
const directory = 'atomic-file-soak';
const snapshotPath = join(directory, 'snapshot.json');
const stagingPath = join(directory, 'snapshot.next');

function payloadFor(revision) {
  return `${revision}:`.repeat(1024);
}

function checksum(payload) {
  return createHash('sha256').update(payload).digest('hex');
}

async function commit(revision) {
  const payload = payloadFor(revision);
  await writeFile(stagingPath, JSON.stringify({ revision, payload, digest: checksum(payload) }));
  await rename(stagingPath, snapshotPath);
}

async function readSnapshot() {
  const { revision, payload, digest } = JSON.parse(await readFile(snapshotPath, 'utf8'));
  assert.ok(Number.isSafeInteger(revision) && revision > 0);
  assert.equal(payload, payloadFor(revision));
  assert.equal(digest, checksum(payload));
  return revision;
}

test('atomic snapshot writer and independent reader stay consistent for 155 seconds', async () => {
  await mkdir(directory);
  await commit(1);
  const started = performance.now();
  let writerFinished = false;
  let readerFailed = false;

  async function writeSnapshots() {
    let revision = 1;
    try {
      while (performance.now() - started < durationMs && !readerFailed) {
        await commit(++revision);
        await delay(100);
      }
      return revision;
    } finally {
      writerFinished = true;
    }
  }

  async function observeSnapshots() {
    let last = 0;
    let observed = 0;
    try {
      while (!writerFinished) {
        const revision = await readSnapshot();
        assert.ok(revision >= last, 'a reader observed an older revision after a newer one');
        if (revision > last) observed += 1;
        last = revision;
        await delay(35);
      }
      return { last, observed };
    } catch (error) {
      readerFailed = true;
      throw error;
    }
  }

  const [revision, { last, observed }] = await Promise.all([writeSnapshots(), observeSnapshots()]);
  const elapsedMs = Math.floor(performance.now() - started);
  assert.ok(elapsedMs >= durationMs);
  assert.ok(observed >= 100, 'the reader should see many written revisions');
  assert.ok(last <= revision, 'the reader cannot see a revision the writer has not committed');
  assert.equal(await readSnapshot(), revision);
  await writeFile(join(directory, 'complete'), JSON.stringify({ elapsedMs, revision, observed }), { flag: 'wx' });
});
