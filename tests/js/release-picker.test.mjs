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

// Exercise the actual app renderer without booting unrelated account/player UI.
const { runInNewContext } = await import('node:vm');
const app = await readFile(new URL('../../narratarr/static/app.js', import.meta.url), 'utf8');
const renderer = app.slice(app.indexOf('function releasesHTML('), app.indexOf('async function showReleases('));
const escape = v => String(v ?? '').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const render = (items, filters = {}, ebook = false, page = 0) => runInNewContext(renderer + '\nreleasesHTML(res)', {
  res:{items,auto_match:85}, state:{drawer:{releaseFilters:filters,releasePage:page}}, selectReleases,
  releaseSource:r=>r.indexer||r.source||'Unknown', isEbook:()=>ebook, drawerBook:()=>({}),
  sourceInfo:name=>({label:name==='librivox'?'LibriVox':'Indexer'}), releaseBitrate:r=>r.bitrate||'', I:{alert:''}, esc:escape,
});
test('renderer escapes release evidence and retains filtered Grab identity', () => {
  const items = rows.map(r=>({...r,source:'prowlarr',usable:true}));
  items[1].release='<img src=x onerror=alert(1)>';
  items[1].indexer='A"/><script>bad()</script>';
  items[1].release_analysis={edition:'unknown',automatic_ok:false,reasons:['<bad>'],indicators:[{label:'<tag>',evidence:'"unsafe"'}],narrators:['<name>']};
  const html = render(items,{format:'M4B',sort:'size'});
  assert.match(html,/data-grab="1"/);
  assert.doesNotMatch(html,/<script>|<img src=x|<bad>|<name>|<tag>/);
  assert.match(html,/1 of 4 releases shown/);
  assert.match(html,/Title match/);
  assert.match(html,/Automatic search skips/);
  assert.match(html,/&lt;img/);
});
test('renderer shows empty/reset states and ebook formats', () => {
  assert.match(render(rows,{format:'FLAC'}),/No releases match these filters/);
  assert.match(render([],{}),/Nothing on your indexers/);
  const html=render(rows,{},true);
  assert.match(html,/value="EPUB"/);
  assert.doesNotMatch(html,/Edition unknown/);
});

test('invalid and infinite numeric values sort after valid values', () => {
  assert.equal(sizeValue('1..2 GB'), null);
  assert.equal(sizeValue('9'.repeat(400)+' GB'), null);
  const values = [{url:'bad',size:'1..2 GB'},{url:'small',size:'1 MB'},{url:'big',size:'1 GB'}];
  assert.deepEqual(selectReleases(values,{sort:'size'}).map(x=>x.item.url),['big','small','bad']);
  assert.deepEqual(selectReleases(values,{sort:'size_asc'}).map(x=>x.item.url),['small','big','bad']);
});

test('page rendering stays bounded while filtering and sorting use all results', () => {
  const values=Array.from({length:123},(_,index)=>({url:String(index),format:'M4B',match:100,size:`${index+1} MB`,usable:true}));
  const first=render(values,{sort:'size_asc'});
  assert.equal((first.match(/data-grab=/g)||[]).length,50);
  assert.match(first,/1–50 of 123/);
  assert.match(first,/data-rel-page="1"/);
  const last=render(values,{sort:'size_asc'},false,2);
  assert.equal((last.match(/data-grab=/g)||[]).length,23);
  assert.match(last,/data-grab="100"/);
  assert.match(last,/101–123 of 123/);
  assert.doesNotMatch(last,/data-grab="0"/);
});

test('source options share friendly labels with rows', () => {
  const html=render([{url:'free',source:'librivox',title:'Neuromancer',match:100,usable:true}]);
  assert.match(html,/<option value="librivox"[^>]*>LibriVox<\/option>/);
  assert.match(html,/Recommended/);
});

test('hints visibly distinguish source narrator metadata from release-name text', () => {
  for (const [evidence,label] of [['source','Source lists narrator'],['name','Name credits narrator']]) {
    const html=render([{url:'one',title:'Book',source:'prowlarr',match:84,usable:true,
      release_analysis:{edition:'unknown',narrators:['Reader'],narrator_evidence:evidence,
        automatic_ok:false,reasons:['Complete title needs review'],
        indicators:[{label:'Adaptation indicated',evidence:'Release name'}]}}]);
    assert.ok(html.includes(label));
    assert.match(html,/Release-name hints/);
    assert.match(html,/Review this release/);
  }
});

test('manual recommendation reasons are escaped and numeric sorts stay literal', () => {
  const items = rows.map(r=>({...r,source:'prowlarr',usable:true,recommendation:{reason:'Name appears; <review> "recording"'}}));
  const html = render(items,{sort:'size_asc'});
  assert.ok(html.indexOf('data-grab="0"') < html.indexOf('data-grab="1"'));
  assert.match(html,/Name appears; &lt;review&gt; &quot;recording&quot;/);
  assert.doesNotMatch(html,/<review>/);
});

test('a reviewable lead explains uncertainty once and retains the automatic-search warning', () => {
  const html=render([{url:'lead',title:'Book',source:'prowlarr',match:84,usable:true,
    recommendation:{reason:'Requested narrator name appears; title needs review'},
    release_analysis:{edition:'unknown',narrators:[],automatic_ok:false,
      reasons:['Complete title needs review'],
      indicators:[{code:'title_uncertain',label:'Check the complete title',evidence:'Unresolved title text'}]}}]);
  assert.match(html,/Requested narrator name appears; title needs review/);
  assert.match(html,/Automatic search skips this release/);
  assert.doesNotMatch(html,/>Check the complete title</);
  assert.doesNotMatch(html,/Review this release: Complete title needs review/);
});
