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
    if (!nodes.has(id)) nodes.set(id, {style:{}, setAttribute(){}, classList:{toggle(){}}, addEventListener(){}, children:[], replaceChildren(...v){this.children=v;}});
    return nodes.get(id);
  };
  const document = {visibilityState:'visible', addEventListener:(k,fn)=>events.set(k,fn), removeEventListener:k=>events.delete(k)};
  const context = vm.createContext({
    console:{info(){},warn(){}}, document, AbortController, Date, CustomEvent:class {},
    HTMLElement:class {attachShadow(){this.shadowRoot={getElementById:node, firstElementChild:{}};} dispatchEvent(){}},
    IntersectionObserver:class {constructor(fn){intersect=fn;} observe(){} disconnect(){}},
    customElements:{get(){},define(k,v){Card=v;}},
    window:{customCards:[], addEventListener(){},removeEventListener(){}, setTimeout:(fn)=>{timers.set(++timerId,fn);return timerId;},clearTimeout:id=>timers.delete(id),loadCardHelpers:helpers || (async()=>({createCardElement:async()=>({remove(){}})}))},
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

// Native modal integration tests execute both real card classes with a small DOM.
function popupSetup({href='https://ha.example/dashboard-all/seguretat',ring=false,loadConsole=true}={}) {
 const registry=new Map(),waiting=new Map(),listeners=new Map(),timers=new Map(),calls=[],offers=[],commands=[];let requests=0,ended=0;
 let context;
 const dispatch=(name,event={})=>{for(const fn of [...(listeners.get(name)||[])])if(listeners.get(name)?.has(fn))fn(event);};
 const current={href};const history=[{href,state:{}}];let at=0;
 class Event {constructor(type,options={}){this.type=type;Object.assign(this,options);}preventDefault(){this.defaultPrevented=true;}stopPropagation(){this.propagationStopped=true;}}
 class Element {
  constructor(){this.isConnected=false;this.children=[];this.handlers=new Map();this.style={values:{},setProperty(name,value){this.values[name]=value;}};this.attrs={};this.textContent='';this.classList={toggle(){}};}
  attachShadow(){const nodes=new Map();this.shadowRoot={firstElementChild:{},innerHTML:'',getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},querySelector:selector=>this.shadowRoot.getElementById(selector),appendChild:child=>{this.children.push(child);child.isConnected=true;child.connectedCallback?.();return child;}};}
  addEventListener(name,fn){if(!this.handlers.has(name))this.handlers.set(name,new Set());this.handlers.get(name).add(fn);}
  dispatchEvent(event){for(const fn of this.handlers.get(event.type)||[])fn(event);}
  setAttribute(name,value){this.attrs[name]=value;}
  getBoundingClientRect(){return {width:this.isConnected?400:0,height:this.isConnected?400:0,left:0,right:400,top:0,bottom:400};}
  appendChild(child){this.children.push(child);child.isConnected=true;child.connectedCallback?.();return child;}
  append(child){return this.appendChild(child);}prepend(child){this.children.unshift(child);}
  remove(){if(!this.isConnected)return;this.isConnected=false;this.disconnectedCallback?.();}
  replaceChildren(...children){this.children=children;}
  showModal(){this.open=true;}
  close(){this.open=false;this.dispatchEvent(new Event('close'));}
  click(){this.dispatchEvent(new Event('click'));}
  async play(){}
 }
 const document={hidden:false,visibilityState:'visible',
  addEventListener:(name,fn)=>{if(!listeners.has(name))listeners.set(name,new Set());listeners.get(name).add(fn);},
  removeEventListener:(name,fn)=>listeners.get(name)?.delete(fn),
  createElement:tag=>registry.has(tag)?new(registry.get(tag))():new Element()};
 const window={location:current,customCards:[],
  addEventListener:document.addEventListener,removeEventListener:document.removeEventListener,
  dispatchEvent:event=>dispatch(event.type,event),
  history:{get state(){return history[at].state;},
   pushState(state,_title,url){history.splice(at+1);history.push({href:String(url),state});at++;current.href=String(url);},
   replaceState(state,_title,url){history[at]={href:String(url),state};current.href=String(url);},
   back(){if(at>0){at--;current.href=history[at].href;dispatch('popstate',new Event('popstate'));}}},
  setTimeout:(fn)=>{const key=timers.size+1;timers.set(key,fn);return key;},clearTimeout:key=>timers.delete(key)};
 const track={enabled:true,stopped:false,stop(){this.stopped=true;}};
 const states={'camera.test':{state:'idle',attributes:{access_token:'fake'}},'event.ring':{state:ring||'unknown',attributes:{event_type:'ring'}},
  'switch.comelit_intercom_automatic_still_previews':{state:'on'},'number.comelit_intercom_still_preview_interval':{state:'30'}};
 let owned=false,active=false;
 const hass={states,callService:async(...args)=>{calls.push(args);active=true;},
  callWS:async msg=>{
   commands.push(msg);
   if(msg.action==='answer'){owned=true;active=true;calls.push(['answer']);}
   if(msg.action==='end'){owned=false;active=false;ended++;}
   return {connected:true,session_active:active,occupied:owned,owned_by_you:owned,ring_pending:!!ring&&!owned,ring_id:ring||null,ring_age:2,audio_age:0,audio_packets:1};
  },connection:{sendMessagePromise:async()=>({}),subscribeMessage:async(_handler,msg)=>{offers.push(msg);active=true;return ()=>{};}}};
 class TestURL extends URL {static createObjectURL(){return 'blob:test';}static revokeObjectURL(){}}
 context=vm.createContext({console:{warn(){},info(){}},HTMLElement:Element,document,window,URL:TestURL,Date,AbortController,CustomEvent:Event,
  customElements:{get:name=>registry.get(name),define(name,cls){registry.set(name,cls);waiting.get(name)?.();},whenDefined:name=>registry.has(name)?Promise.resolve():new Promise(resolve=>waiting.set(name,resolve))},
  IntersectionObserver:class{constructor(fn){this.fn=fn;}observe(){this.fn([{isIntersecting:true}]);}disconnect(){}},
  navigator:{mediaDevices:{getUserMedia:async()=>{requests++;return {getAudioTracks:()=>[track],getTracks:()=>[track]};}}},
  RTCPeerConnection:class{constructor(){this.connectionState='connected';}addTransceiver(){return {setCodecPreferences(){}};}async createOffer(){return {sdp:'v=0\r\n'};}async setLocalDescription(x){this.localDescription=x;}close(){}},
  RTCRtpSender:{getCapabilities:()=>({codecs:[]})},MediaStream:class{addTrack(){}},
  setTimeout:(fn,delay)=>{if(delay===500){fn();return 0;}return window.setTimeout(fn);},clearTimeout:window.clearTimeout,
  fetch:async()=>({ok:true,blob:async()=>({})})});
 const load=()=>vm.runInContext(fs.readFileSync(path.join(__dirname,'../custom_components/comelit_intercom/www/comelit-doorbell-card.js'),'utf8'),context);
 if(loadConsole)load();
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../custom_components/comelit_intercom/www/comelit-intercom-card.js'),'utf8'),context);
 const card=new(registry.get('comelit-intercom-card'))();
 card.setConfig({camera_entity:'camera.test',popup:{hash:'#videoporter',path:'/dashboard-all/seguretat',title:'Videoporter',config_entry_id:'entry-one',
  doorbell_entity:'event.ring',start_entity:'button.start',image_entity:'image.ring',doors:[]}});
 card.hass=hass;card.isConnected=true;card.connectedCallback();
 return {card,hass,window,document,dispatch,load,track,calls,offers,commands,timers,requests:()=>requests,ended:()=>ended};
}
const settlePopup=async()=>{for(let i=0;i<30;i++)await Promise.resolve();};

test('tile opens one receive-only modal; another HA update cannot duplicate it',async()=>{
 const s=popupSetup();await s.card._openControls(true,true);const dialog=s.card._dialog;
 assert.ok(dialog);assert.equal(dialog._card._state,'viewing');assert.equal(s.requests(),0);assert.equal(s.calls.length,0);assert.equal(s.offers.length,1);
 s.card.hass=s.hass;await settlePopup();assert.equal(s.card._dialog,dialog);assert.equal(s.calls.length,0);assert.equal(s.offers.length,1);
 dialog.close();assert.equal(s.card._dialog,null);assert.equal(s.ended(),0);assert.equal(new URL(s.window.location.href).hash,'');
});
test('closing a conversation modal stops mic tracks and sends owner End exactly once',async()=>{
 const s=popupSetup();await s.card._openControls(true,true);const dialog=s.card._dialog;
 await dialog._card._answer();assert.equal(s.requests(),1);dialog.close();await settlePopup();
 assert.equal(s.track.stopped,true);assert.equal(s.ended(),1);assert.equal(s.window.comelitActiveDialog,null);
});
test('browser Back closes the modal and releases its media',async()=>{
 const s=popupSetup();await s.card._openControls(true,true);await s.card._dialog._card._answer();
 s.window.history.back();await settlePopup();assert.equal(s.card._dialog,null);assert.equal(s.track.stopped,true);assert.equal(s.ended(),1);
});
test('a hidden tab closes the popup; background HA updates cannot reopen it or start speech',async()=>{
 const s=popupSetup();await s.card._openControls(true,true);s.document.hidden=true;s.document.visibilityState='hidden';
 s.dispatch('visibilitychange');s.card.hass=s.hass;await settlePopup();assert.equal(s.card._dialog,null);assert.equal(s.requests(),0);
});
test('notification body deep-link opens controls without placing an idle manual call',async()=>{
 const s=popupSetup({href:'https://ha.example/dashboard-all/seguretat#videoporter'});await settlePopup();
 assert.ok(s.card._dialog);assert.equal(s.calls.length,0);assert.equal(s.requests(),0);s.card._dialog.close();
});
test('notification Answer is consumed only after a visible modal mounts and accepts the current ring',async()=>{
 const ring=new Date().toISOString();const s=popupSetup({ring,href:`https://ha.example/dashboard-all/seguretat?comelit_answer=${encodeURIComponent(ring)}&comelit_entry=entry-one#videoporter`});
 await settlePopup();assert.equal(s.requests(),1);assert.equal(s.card._dialog._card._state,'answered');
 assert.equal(new URL(s.window.location.href).searchParams.has('comelit_answer'),false);s.card._dialog.close();
});
test('an expired notification never falls back to a manual call when opening the popup',async()=>{
 const ring=new Date(Date.now()-60000).toISOString();const s=popupSetup({href:`https://ha.example/dashboard-all/seguretat?comelit_answer=${encodeURIComponent(ring)}&comelit_entry=entry-one#videoporter`});
 await settlePopup();assert.ok(s.card._dialog);assert.equal(s.calls.length,0);assert.equal(s.requests(),0);s.card._dialog.close();
});
test('closing while the console module loads cannot mount late media or capture a microphone',async()=>{
 const s=popupSetup({loadConsole:false});const opening=s.card._openControls(true,true);s.card._dialog.close();s.load();await opening;
 assert.equal(s.card._dialog,null);assert.equal(s.calls.length,0);assert.equal(s.requests(),0);assert.ok(s.timers.size);
});

test('an explicit tile click stays receive-only even with a leftover Answer query',async()=>{
 const ring=new Date().toISOString();const s=popupSetup({ring,href:`https://ha.example/dashboard-all/seguretat?comelit_answer=${encodeURIComponent(ring)}&comelit_entry=entry-one`});
 await s.card._openControls(true,true);assert.equal(s.requests(),0);assert.equal(s.card._dialog._card._state,'ringing');
 s.card._dialog.close();assert.equal(new URL(s.window.location.href).searchParams.has('comelit_answer'),false);
});

test('closing after mount but before health returns cannot begin a late manual view',async()=>{
 const s=popupSetup(),d=deferred();s.hass.callWS=()=>d.promise;
 const opening=s.card._openControls(true,true);await settlePopup();assert.ok(s.card._dialog._card);
 s.card._dialog.close();d.resolve({connected:true,session_active:false,ring_pending:false});await opening;
 assert.equal(s.card._dialog,null);assert.equal(s.offers.length,0);assert.equal(s.requests(),0);assert.equal(s.calls.length,0);
});

test('video metadata resizes the popup to the real aspect ratio without restarting media',async()=>{
 const s=popupSetup();await s.card._openControls(true,true);
 const dialog=s.card._dialog,card=dialog._card,peer=card._pc,modal=dialog.shadowRoot.querySelector('dialog');
 const video=card.shadowRoot.getElementById('stream');video.srcObject={};
 video.videoWidth=640;video.videoHeight=480;video.dispatchEvent({type:'loadedmetadata'});
 assert.equal(Number(modal.style.values['--comelit-source-ratio']),4/3);
 assert.equal(Number(card.style.values['--comelit-video-ratio']),4/3);
 video.videoWidth=800;video.videoHeight=480;video.dispatchEvent({type:'resize'});
 assert.equal(Number(modal.style.values['--comelit-source-ratio']),5/3);
 assert.equal(card._pc,peer);assert.equal(s.offers.length,1);assert.equal(s.requests(),0);
 dialog.close();
});

test('footer call icon opens directly in conversation mode without starting a separate view',async()=>{
 const s=popupSetup();s.card.shadowRoot.getElementById('call-button').click();await settlePopup();
 assert.equal(s.card._dialog._card._state,'answered');assert.equal(s.requests(),1);
 assert.equal(s.commands.filter(c=>c.action==='answer').length,1);assert.equal(s.offers.length,1);
 s.card._dialog.close();await settlePopup();assert.equal(s.ended(),1);assert.equal(s.track.stopped,true);
});
test('footer call icon answers the current ring instead of initiating a manual call',async()=>{
 const ring=new Date().toISOString();const s=popupSetup({ring});
 s.card.shadowRoot.getElementById('call-button').click();await settlePopup();
 const answer=s.commands.find(c=>c.action==='answer');assert.equal(answer.ring_id,ring);
 assert.equal(s.requests(),1);assert.equal(s.card._dialog._card._state,'answered');s.card._dialog.close();
});
test('call mode is not stored in the URL or replayed by returning to the popup route',async()=>{
 const s=popupSetup();s.card.shadowRoot.getElementById('call-button').click();await settlePopup();
 const href=s.window.location.href;s.card._dialog.close();await settlePopup();
 s.window.history.pushState({},'',href);s.window.dispatchEvent({type:'popstate'});await settlePopup();
 assert.equal(s.requests(),1);assert.equal(s.commands.filter(c=>c.action==='answer').length,1);
 assert.equal(s.card._dialog._card._state,'idle');s.card._dialog.close();
});
test('closing call-mode popup before health returns cannot capture a late microphone',async()=>{
 const s=popupSetup(),d=deferred();s.hass.callWS=()=>d.promise;
 s.card.shadowRoot.getElementById('call-button').click();await settlePopup();s.card._dialog.close();
 d.resolve({connected:true,session_active:false,ring_pending:false});await settlePopup();
 assert.equal(s.requests(),0);assert.equal(s.offers.length,0);assert.equal(s.card._dialog,null);
});
