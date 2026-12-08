import test from 'node:test';
import assert from 'node:assert/strict';
// The app has no build step or package.json: load this pure module as ESM on Node 20 too.
import { readFile } from 'node:fs/promises';
const source = await readFile(new URL('../../narratarr/static/release-picker.js', import.meta.url), 'utf8');
const { selectReleases, sizeValue } = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
const rows = [
  {url:'mp3', format:'MP3', indexer:'A', seeders:5, size:'900 MB', bitrate:'64 Kbps', match:100},
  {url:'m4b', format:'m4b', indexer:'B', seeders:0, size:'1.1 GB', bitrate:'128 Kbps', match:90},
  {url:'unknown', indexer:'A', match:80},
  {url:'opus', format:'OPUS', indexer:'B', seeders:1, size:'500 MB'},
];
test('format filtering preserves the original grab index after sorting', () => {
  assert.deepEqual(selectReleases(rows, {format:'M4B'}).map(x=>[x.item.url,x.index]), [['m4b',1]]);
  assert.deepEqual(selectReleases(rows, {format:'UNKNOWN'}).map(x=>x.index), [2]);
  assert.deepEqual(selectReleases(rows, {format:'OTHER'}).map(x=>x.index), [3]);
  assert.deepEqual(selectReleases(rows, {indexer:'B', sort:'size'}).map(x=>x.index), [1,3]);
  assert.equal(selectReleases(rows, {format:'FLAC'}).length, 0);
  assert.equal(selectReleases(rows).length, 4);
});
test('numeric sorts put unknown values last and preserve the source list', () => {
  for (const sort of ['size','bitrate','seeders','match']) {
    const selected = selectReleases(rows,{sort});
    const missing = sort === 'bitrate' ? ['unknown','opus'] : sort === 'match' ? ['opus'] : ['unknown'];
    assert.deepEqual(selected.slice(-missing.length).map(x=>x.item.url), missing);
  }
  assert.deepEqual(rows.map(x=>x.url), ['mp3','m4b','unknown','opus']);
  assert.ok(sizeValue('1.1 GB') > sizeValue('900 MB'));
  assert.equal(sizeValue(''), null);
});
