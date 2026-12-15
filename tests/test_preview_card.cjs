const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function deferred() { let resolve; const promise = new Promise(r => resolve = r); return {promise, resolve}; }
function setup({fetcher, helpers}={}) {
  let Card, intersect;
  const timers = new Map(), events = new Map(), nodes = new Map(); let timerId=0;
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {style:{}, classList:{toggle(){}}, addEventListener(){}, children:[], replaceChildren(...v){this.children=v;}});
    return nodes.get(id);
  };
  const document = {visibilityState:'visible', addEventListener:(k,fn)=>events.set(k,fn), removeEventListener:k=>events.delete(k)};
  const context = vm.createContext({
    console:{info(){},warn(){}}, document, AbortController, Date, CustomEvent:class {},
    HTMLElement:class {attachShadow(){this.shadowRoot={getElementById:node, firstElementChild:{}};} dispatchEvent(){}},
    IntersectionObserver:class {constructor(fn){intersect=fn;} observe(){} disconnect(){}},
    customElements:{get(){},define(k,v){Card=v;}},
    window:{customCards:[], setTimeout:(fn)=>{timers.set(++timerId,fn);return timerId;},clearTimeout:id=>timers.delete(id),loadCardHelpers:helpers || (async()=>({createCardElement:async()=>({remove(){}})}))},
    fetch:fetcher || (async()=>({ok:true,blob:async()=>({})})),
    URL:{createObjectURL:()=> 'blob:test',revokeObjectURL(){}},
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../custom_components/comelit_intercom/www/comelit-intercom-card.js'),'utf8'),context);
  const card=new Card();card.setConfig({camera_entity:'camera.test'});
  const states={'switch.comelit_intercom_automatic_still_previews':{state:'on'},'number.comelit_intercom_still_preview_interval':{state:'1'},'camera.test':{attributes:{access_token:'fake'}}};
  card.hass={states};card.connectedCallback();intersect([{isIntersecting:true}]);
  return {card,states,timers,node,document,events,intersect:visible=>intersect([{isIntersecting:visible}])};
}

test('hidden tabs abort in-flight stills and reject late results without scheduling more work',async()=>{
  const request=deferred();const s=setup({fetcher:()=>request.promise});
  const pending=s.card._captureStill();const signal=s.card._captureController.signal;
  s.document.visibilityState='hidden';s.events.get('visibilitychange')();
  assert.equal(signal.aborted,true);
  request.resolve({ok:true,blob:async()=>({})});await pending;
  assert.equal(s.card._lastStillAt,null);assert.equal(s.timers.size,0);
});

test('ordinary HA state updates do not discard an otherwise valid pending still',async()=>{
  const request=deferred();const s=setup({fetcher:()=>request.promise});
  const pending=s.card._captureStill();
  s.card.hass={states:s.states};
  request.resolve({ok:true,blob:async()=>({})});await pending;
  assert.ok(s.card._lastStillAt);assert.equal(s.node('image').src,'blob:test');
});

test('disabled previews keep the previous still and never schedule a capture',()=>{
  const s=setup();s.node('image').src='blob:previous';s.card._lastStillAt=new Date();
  s.states['switch.comelit_intercom_automatic_still_previews'].state='off';s.card.hass={states:s.states};
  assert.equal(s.node('image').src,'blob:previous');assert.equal(s.timers.size,0);
});

test('late live-card creation cannot mount a camera after the card disconnects',async()=>{
  const created=deferred();const s=setup({helpers:async()=>({createCardElement:()=>created.promise})});
  s.states['number.comelit_intercom_still_preview_interval'].state='0';s.card.hass={states:s.states};
  await Promise.resolve();const pending=s.card._liveCardPromise;s.card.disconnectedCallback();
  created.resolve({remove(){}});await pending;
  assert.equal(s.card._liveCard,null);assert.equal(s.node('live-slot').children.length,0);assert.equal(s.timers.size,0);
});

test('hide then show while live helpers load recovers without waiting for another HA update',async()=>{
  const loading=deferred();let count=0;
  const s=setup({helpers:()=>loading.promise});
  s.states['number.comelit_intercom_still_preview_interval'].state='0';s.card.hass={states:s.states};
  const first=s.card._liveCardPromise;
  s.intersect(false);s.intersect(true);
  loading.resolve({createCardElement:async()=>({remove(){},ordinal:++count})});
  await first;
  if(s.card._liveCardPromise) await s.card._liveCardPromise;
  assert.ok(s.card._liveCard);
  assert.equal(s.node('live-slot').children.length,1);
  assert.equal(count,1);
});
