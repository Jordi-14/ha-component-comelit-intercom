const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
function deferred(){let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};}
function setup({capture,deny=false}={}){
 let Card,requests=0,timerId=0;const audio=[],calls=[],offers=[],timers=new Map(),nodes=new Map();
 const node=id=>{if(!nodes.has(id))nodes.set(id,{textContent:'',style:{},disabled:false,attrs:{},setAttribute(k,v){this.attrs[k]=v;},addEventListener(){},append(){},prepend(){},play:async()=>{}});return nodes.get(id);};
 const track={enabled:true,stopped:false,stop(){this.stopped=true;}};
 const stream={getAudioTracks:()=>[track],getTracks:()=>[track]};
 const context=vm.createContext({console:{info(){},warn(){}},Date,URL,
  HTMLElement:class{attachShadow(){this.shadowRoot={getElementById:node};}getBoundingClientRect(){return {width:100,height:100};}},
  document:{hidden:false,addEventListener(){},removeEventListener(){},createElement:()=>node('door')},
  customElements:{get(){},define(k,v){Card=v;}},
  window:{customCards:[],addEventListener(){},removeEventListener(){}},
  navigator:{mediaDevices:deny?undefined:{getUserMedia:async()=>{requests++;return capture?capture():stream;}}},
  RTCRtpSender:{getCapabilities:()=>({codecs:[{mimeType:'audio/opus'},{mimeType:'audio/PCMU'},{mimeType:'audio/PCMA'}]})},
  RTCPeerConnection:class{
   addTransceiver(kind,options){const t={kind,options,setCodecPreferences(c){this.codecs=c;}};if(kind!=='video')audio.push(t);return t;}
   async createOffer(){return {sdp:'v=0\r\n'};}async setLocalDescription(x){this.localDescription=x;}close(){}
  },MediaStream:class{addTrack(){}},
  setTimeout:(fn,delay)=>{if(delay===500){fn();return ++timerId;}timers.set(++timerId,fn);return timerId;},clearTimeout:id=>timers.delete(id)
 });
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../custom_components/comelit_intercom/www/comelit-doorbell-card.js'),'utf8'),context);
 const card=new Card();card.setConfig({camera_entity:'camera.intercom',doorbell_entity:'event.ring',start_entity:'button.start',answer_entity:'button.answer',stop_entity:'button.stop',doors:[]});
 const hass={states:{'camera.intercom':{state:'idle'},'event.ring':{state:'unknown',attributes:{}}},callService:async(...a)=>{calls.push(a);},callWS:async msg=>{
 if(msg.action==='answer'){await hass.callService('comelit_intercom','conversation',{entity_id:'button.answer'});return {owned_by_you:true,occupied:true};}
 if(msg.action==='end'){await hass.callService('comelit_intercom','conversation',{entity_id:'button.stop'});return {};}
 return {session_active:false,connected:true,video_age:null,audio_age:null,owned_by_you:card._owned,occupied:card._owned};
},connection:{sendMessagePromise:async()=>({}),subscribeMessage:async(_handler,msg)=>{offers.push(msg);return ()=>{};}}};
 card.hass=hass;
 return {card,hass,track,stream,audio,calls,offers,node,timers,context,requests:()=>requests};
}

test('idle and HA state updates never request images or microphone access',()=>{
 const s=setup();for(let i=0;i<20;i++)s.card.hass=s.hass;
 assert.equal(s.requests(),0);assert.equal(s.calls.length,0);assert.equal(s.node('stream').srcObject,undefined);
});
test('view-only never captures microphone and negotiates G711 receive audio',async()=>{
 const s=setup();await s.card._view();assert.equal(s.requests(),0);
 assert.equal(s.audio[0].options.direction,'recvonly');assert.deepEqual(Array.from(s.audio[0].codecs,c=>c.mimeType),['audio/PCMA','audio/PCMU']);
 assert.equal(s.calls.length,0);assert.equal(s.offers[0].type,'camera/webrtc/offer');assert.equal(s.card._state,'viewing');
});
test('Talk works without any preceding ring and enables microphone after acceptance',async()=>{
 const s=setup();await s.card._answer();assert.equal(s.calls[0][2].entity_id,'button.answer');assert.equal(s.card._state,'answered');assert.equal(s.track.enabled,true);assert.equal(s.requests(),1);
});
test('microphone and speaker toggles are independent',async()=>{
 const s=setup();await s.card._answer();s.card._toggleMic();assert.equal(s.track.enabled,false);
 s.card._toggleSpeaker();assert.equal(s.node('stream').muted,true);assert.equal(s.track.enabled,false);
 s.card._toggleMic();assert.equal(s.track.enabled,true);assert.equal(s.node('stream').muted,true);
});
test('device ends call: stop microphone, clear video and recover next ring without issuing Stop',async()=>{
 const s=setup();await s.card._answer();s.hass.states['camera.intercom'].state='streaming';s.card.hass=s.hass;
 s.hass.states['camera.intercom'].state='idle';s.card.hass=s.hass;
 assert.equal(s.track.stopped,true);assert.equal(s.card._micWanted,false);assert.equal(s.card._state,'ended');assert.equal(s.card._pc,null);
 assert.equal(s.calls.length,1);
 s.hass.states['event.ring']={state:new Date().toISOString(),attributes:{event_type:'ring'}};s.card.hass=s.hass;
 assert.equal(s.card._state,'ringing');assert.equal(s.node('answer-btn-label').textContent,'Answer call');
});
test('new ring replaces stale answered state even without an intermediate idle update',async()=>{
 const s=setup();await s.card._answer();s.hass.states['event.ring']={state:new Date().toISOString(),attributes:{event_type:'ring'}};s.card.hass=s.hass;
 assert.equal(s.card._state,'ringing');assert.equal(s.track.stopped,true);assert.equal(s.requests(),1);
});
test('dismiss while microphone permission is pending stops late tracks and prevents signaling',async()=>{
 const d=deferred(),started=deferred();const s=setup({capture:()=>{started.resolve();return d.promise;}});
 const answering=s.card._answer();await started.promise;await s.card._dismiss();d.resolve(s.stream);await answering;
 assert.equal(s.track.stopped,true);assert.equal(s.card._pc,null);assert.equal(s.card._state,'idle');assert.equal(s.card._micWanted,false);
});
test('answer rejection never acquires the microphone or displays an answered call',async()=>{
 const s=setup();s.hass.callService=async()=>{throw new Error('Panel refused');};await s.card._answer();
 assert.equal(s.requests(),0);assert.equal(s.card._state,'failed');assert.match(s.card._status,/Panel refused/);
});
test('plain HTTP accurately reports microphone requirement and remains receive-only',async()=>{
 const s=setup({deny:true});await s.card._answer();assert.equal(s.audio[0].options.direction,'recvonly');assert.match(s.card._micError,/HTTPS/);assert.equal(s.node('mic-chip').disabled,true);
});
test('microphone permission denial keeps entrance audio usable and reports the error',async()=>{
 const s=setup({capture:async()=>{throw {name:'NotAllowedError'};}});await s.card._answer();assert.equal(s.audio[0].options.direction,'recvonly');assert.match(s.card._micError,/permission denied/);
});
test('reconnection preserves a deliberately muted microphone',async()=>{
 const s=setup();await s.card._answer();s.card._setMicEnabled(false);s.card._teardownWebrtc();await s.card._startWebrtc();assert.equal(s.track.enabled,false);
});
test('transport retry budget is bounded instead of creating an endless media-start loop',()=>{
 const s=setup();s.card._state='viewing';s.card._scheduleRetry();s.card._scheduleRetry();s.card._scheduleRetry();assert.equal(s.card._state,'failed');assert.equal(s.timers.size,0);
});
test('health polling only reads status and ends an orphaned microphone session',async()=>{
 const s=setup();await s.card._answer();s.card._connected=true;s.card._observedActive=true;await s.card._pollHealth();assert.equal(s.card._state,'ended');assert.equal(s.track.stopped,true);assert.equal(s.calls.length,1);
});
test('a stale health reply cannot terminate a newer operation',async()=>{
 const s=setup(),d=deferred();s.card._connected=true;s.card._observedActive=true;s.hass.callWS=()=>d.promise;
 const pending=s.card._pollHealth();s.card._operationGeneration++;s.card._state='answered';d.resolve({session_active:false});await pending;assert.equal(s.card._state,'answered');
});
test('door controls dispatch the configured lock and actuator separately',async()=>{
 const s=setup();await s.card._openDoor({name:'Exterior door',entity:'lock.exterior'});await s.card._openDoor({name:'Interior door',entity:'lock.interior'});
 assert.deepEqual(s.calls.map(c=>[c[0],c[1],c[2].entity_id]),[['lock','open','lock.exterior'],['lock','open','lock.interior']]);
});

test('viewing a native ring keeps Answer semantics and never opens microphone',async()=>{
 const s=setup();s.card._state='ringing';await s.card._view();assert.equal(s.card._state,'ringing');assert.equal(s.node('answer-btn-label').textContent,'Answer call');assert.equal(s.requests(),0);
});

test('leaving an idle console never stops another viewer or an unanswered unviewed ring',()=>{
 const s=setup();s.hass.states['camera.intercom'].state='streaming';s.card.hass=s.hass;s.card._leave();assert.equal(s.calls.length,0);
 s.card._state='ringing';s.card._leave();assert.equal(s.calls.length,0);
});
test('leaving a console-owned conversation stops local tracks and requests backend cleanup',async()=>{
 const s=setup();await s.card._answer();s.card._leave();assert.equal(s.track.stopped,true);assert.equal(s.calls.at(-1)[2].entity_id,'button.stop');
});

test('blocked browser playback provides an explicit user gesture recovery control',async()=>{
 const s=setup();s.node('stream').play=async()=>{throw new Error('NotAllowedError');};s.card._playVideo(s.node('stream'));await Promise.resolve();await Promise.resolve();
 assert.equal(s.card._playbackBlocked,true);assert.equal(s.node('speaker-btn-label').textContent,'Enable entrance sound');
 s.node('stream').play=async()=>{};s.card._toggleSpeaker();await Promise.resolve();assert.equal(s.card._playbackBlocked,false);assert.equal(s.node('stream').muted,false);
});

test('stalled source audio is visible and mutes a conversation microphone',async()=>{
 const s=setup();await s.card._answer();s.card._connected=true;
 s.hass.callWS=async()=>({owned_by_you:s.card._owned,occupied:s.card._owned,session_active:true,connected:true,video_age:0.1,audio_age:15,microphone_frames:100});
 await s.card._pollHealth();assert.equal(s.track.enabled,false);assert.match(s.card._status,/Entrance audio stalled/);
});

test('an accepted call that never receives source audio also exposes the failure',async()=>{
 const s=setup();await s.card._answer();s.card._connected=true;s.card._callStartedAt=Date.now()-20000;
 s.hass.callWS=async()=>({owned_by_you:s.card._owned,occupied:s.card._owned,session_active:true,connected:true,video_age:0.1,audio_age:null,audio_packets:0,microphone_frames:100});
 await s.card._pollHealth();assert.equal(s.track.enabled,false);assert.match(s.card._status,/Entrance audio stalled/);
});

test('a new ring in the same HA update as old-call idle retains its Answer state',async()=>{
 const s=setup();await s.card._answer();s.hass.states['camera.intercom'].state='streaming';s.card.hass=s.hass;
 s.hass.states['camera.intercom'].state='idle';s.hass.states['event.ring']={state:new Date().toISOString(),attributes:{event_type:'ring'}};
 s.card.hass=s.hass;assert.equal(s.card._state,'ringing');assert.equal(s.node('answer-btn-label').textContent,'Answer call');assert.equal(s.track.stopped,true);
});

test('dismissing an unanswered native view closes local media without rejecting the visitor',async()=>{
 const s=setup();s.card._state='ringing';await s.card._view();await s.card._dismiss();
 assert.equal(s.card._pc,null);assert.equal(s.calls.length,0);assert.equal(s.offers.length,1);
 assert.match(s.card._status,/other stations can still answer/);
});

test('leaving an unanswered native view preserves the invitation for other stations',async()=>{
 const s=setup();s.card._state='ringing';await s.card._view();s.card._leave();
 assert.equal(s.card._pc,null);assert.equal(s.calls.length,0);assert.equal(s.offers.length,1);
});

test('a live ring is shown when the Mac clock is behind HA',()=>{
 const s=setup();s.hass.states['event.ring']={state:new Date(Date.now()+300000).toISOString(),attributes:{event_type:'ring'}};
 s.card.hass=s.hass;assert.equal(s.card._state,'ringing');assert.equal(s.node('answer-btn-label').textContent,'Answer call');
});
test('server ring health recovers the current invitation without browser wall-clock comparisons',()=>{
 const s=setup();s.card._syncRingHealth({ring_pending:true,ring_id:'one',ring_age:3});assert.equal(s.card._state,'ringing');
 s.card._syncRingHealth({ring_pending:true,ring_id:'one',ring_age:35});assert.equal(s.card._state,'ended');
});
test('server polling does not redisplay a locally dismissed ring but accepts the next one',async()=>{
 const s=setup();s.card._syncRingHealth({ring_pending:true,ring_id:'one',ring_age:3});await s.card._dismiss();
 s.card._syncRingHealth({ring_pending:true,ring_id:'one',ring_age:5});assert.equal(s.card._state,'idle');
 s.hass.states['event.ring']={state:new Date().toISOString(),attributes:{event_type:'ring'}};s.card.hass=s.hass;
 assert.equal(s.card._state,'ringing');
});

function notification(s, ring, entry='entry-one') {
 s.card._config.config_entry_id='entry-one';
 s.context.window.location={href:`https://ha.example/comelit-test/phone?comelit_answer=${encodeURIComponent(ring)}&comelit_entry=${entry}`};
 s.context.window.history={state:{},replaceState(_state,_title,url){s.context.window.location.href=String(url);}};
 s.card._readNotificationRequest();
 s.card._connected=true;
}
function incoming(s, ring) {
 s.hass.states['event.ring']={state:ring,attributes:{event_type:'ring'}};
 s.card.hass=s.hass;
 const transport=s.hass.callWS; s.hass.callWS=async msg=>msg.action==='status'?{owned_by_you:s.card._owned,occupied:s.card._owned,session_active:true,connected:true,ring_pending:!s.card._owned,ring_id:ring,ring_age:4,audio_packets:1,audio_age:.1}:transport(msg);
}
test('notification Answer consumes its URL once and answers only the current native ring',async()=>{
 const s=setup(),ring=new Date().toISOString();incoming(s,ring);notification(s,ring);
 await s.card._pollHealth();await s.card._pollHealth();
 assert.equal(s.calls.filter(c=>c[2].entity_id==='button.answer').length,1);
 assert.equal(s.requests(),1);assert.equal(s.card._state,'answered');
 assert.equal(new URL(s.context.window.location.href).searchParams.has('comelit_answer'),false);
});
test('an expired notification never falls back to a manual Talk call',async()=>{
 const s=setup(),ring=new Date().toISOString();incoming(s,ring);notification(s,ring);
 s.hass.callWS=async()=>({owned_by_you:s.card._owned,occupied:s.card._owned,session_active:false,connected:true,ring_pending:false,ring_age:40,ring_id:null});
 await s.card._pollHealth();assert.equal(s.calls.length,0);assert.equal(s.requests(),0);assert.match(s.card._status,/call has ended/);
});
test('an older notification cannot answer a newer visitor',async()=>{
 const s=setup(),old=new Date(Date.now()-60000).toISOString(),ring=new Date().toISOString();incoming(s,ring);notification(s,old);
 await s.card._pollHealth();assert.equal(s.calls.length,0);assert.equal(s.requests(),0);assert.equal(s.card._state,'ringing');
});
test('a notification scoped to another integration entry does nothing',async()=>{
 const s=setup(),ring=new Date().toISOString();incoming(s,ring);notification(s,ring,'other-entry');
 await s.card._pollHealth();assert.equal(s.calls.length,0);assert.equal(s.requests(),0);
});
test('Dismiss cancels a queued notification Answer before health polling resolves',async()=>{
 const s=setup(),ring=new Date().toISOString();incoming(s,ring);notification(s,ring);
 await s.card._dismiss();await s.card._pollHealth();assert.equal(s.calls.length,0);assert.equal(s.requests(),0);assert.equal(s.card._state,'idle');
});
test('HTTP phone context offers HTTPS without answering or silently losing the microphone',async()=>{
 const s=setup({deny:true}),ring=new Date().toISOString();incoming(s,ring);notification(s,ring);
 s.card._config.secure_url='https://ha.example/comelit-test/phone';
 await s.card._pollHealth();assert.equal(s.calls.length,0);assert.equal(s.requests(),0);
 assert.equal(s.node('secure-link').hidden,false);assert.equal(new URL(s.node('secure-link').href).searchParams.get('comelit_answer'),ring);
 await s.card._answer();assert.equal(s.calls.length,0);
});
test('ring preview rejects a previous visitor image and refreshes the new still without starting media',()=>{
 const s=setup(),ring=new Date().toISOString();s.card._config.image_entity='image.ring';
 s.hass.states['image.ring']={state:new Date(Date.now()-60000).toISOString(),attributes:{entity_picture:'/api/image_proxy/image.ring'}};
 incoming(s,ring);assert.equal(s.node('ring-image').hidden,true);
 s.hass.states['image.ring'].state=new Date(Date.now()+1000).toISOString();s.card.hass=s.hass;
 assert.equal(s.node('ring-image').hidden,false);const first=s.node('ring-image').src;
 s.hass.states['image.ring'].state=new Date(Date.now()+2000).toISOString();s.card.hass=s.hass;
 assert.notEqual(s.node('ring-image').src,first);assert.equal(s.calls.length,0);assert.equal(s.requests(),0);
});
test('rapid double taps on one door never duplicate its in-flight command',async()=>{
 const s=setup(),d=deferred();s.hass.callService=async(...args)=>{s.calls.push(args);await d.promise;};
 const door={name:'Exterior door',entity:'lock.exterior'};const opening=s.card._openDoor(door);
 await s.card._openDoor(door);assert.equal(s.calls.length,1);d.resolve();await opening;assert.equal(s.card._doorBusy.size,0);
});


test('backgrounding the phone stops its microphone and cannot auto-answer in the background',async()=>{
 const s=setup();s.card.connectedCallback();await s.card._answer();s.context.document.hidden=true;s.card._onVisibilityChanged();
 assert.equal(s.track.stopped,true);assert.equal(s.calls.at(-1)[2].entity_id,'button.stop');
 const ring=new Date().toISOString();incoming(s,ring);notification(s,ring);const before=s.calls.length;
 await s.card._pollHealth();assert.equal(s.calls.length,before);
});

const settleNative=()=>new Promise(setImmediate);

function nativeMic(s,{start}={}) {
 const messages=[],stops=[];let next=0;
 const external={config:{webrtc:{hasCameraMicrophoneStream:true}},
  sendMessage:async message=>{messages.push(message);return start?start(message):{session_id:`app-mic-${++next}`};},
  fireMessage:message=>stops.push(message)};
 s.hass.auth={external};s.card._config.secure_url='https://ha.example/comelit-test/phone';s.card.connectedCallback();
 return {external,messages,stops};
}
test('HTTP Companion Talk uses the advertised native microphone after backend acceptance',async()=>{
 const s=setup({deny:true});let accepted=false;const app=nativeMic(s,{start:async()=>{assert.equal(accepted,true);return {session_id:'native-one'};}});
 s.hass.callService=async(...args)=>{s.calls.push(args);accepted=true;};
 await s.card._answer();await settleNative();assert.equal(s.requests(),0);assert.equal(app.messages[0].type,'webrtc/stream/start');
 assert.equal(app.messages[0].payload.entity_id,'camera.intercom');assert.equal(app.messages[0].payload.stream_type,'microphone');
 assert.equal(s.card._appMicSession,'native-one');assert.equal(s.card._micEnabled(),true);assert.equal(s.node('secure-link').hidden,true);
 assert.equal(s.audio[0].options.direction,'recvonly');
});
test('view-only never requests the Companion microphone',async()=>{
 const s=setup({deny:true}),app=nativeMic(s);await s.card._view();assert.equal(app.messages.length,0);assert.equal(s.card._micEnabled(),false);
});
test('native mic mute and unmute leave video and entrance playback independent',async()=>{
 const s=setup({deny:true}),app=nativeMic(s);await s.card._answer();await settleNative();const pc=s.card._pc;
 s.card._toggleMic();assert.equal(app.stops[0].payload.session_id,'app-mic-1');assert.equal(s.card._micEnabled(),false);
 s.card._toggleSpeaker();assert.equal(s.node('stream').muted,true);
 s.card._toggleMic();await settleNative();
 assert.equal(s.card._appMicSession,'app-mic-2');assert.equal(s.card._pc,pc);assert.equal(s.node('stream').muted,true);
});
test('End closes both app microphone and local video',async()=>{
 const s=setup({deny:true}),app=nativeMic(s);await s.card._answer();await settleNative();await s.card._dismiss();
 assert.equal(app.stops[0].type,'webrtc/stream/stop');assert.equal(s.card._pc,null);assert.equal(s.card._appMicSession,null);
 assert.equal(s.calls.at(-1)[2].entity_id,'button.stop');
});
test('End during native permission setup stops its late session instead of reviving capture',async()=>{
 const s=setup({deny:true}),d=deferred(),app=nativeMic(s,{start:()=>d.promise});
 await s.card._answer();assert.equal(s.card._appMicStarting,true);await s.card._dismiss();d.resolve({session_id:'late-native'});
 await settleNative();assert.equal(app.stops[0].payload.session_id,'late-native');assert.equal(s.card._micEnabled(),false);assert.equal(s.card._state,'idle');
});
test('a stale native permission result cannot stop a newer unmuted session',async()=>{
 const s=setup({deny:true}),d=deferred();let count=0;const app=nativeMic(s,{start:()=>++count===1?d.promise:{session_id:'new-native'}});
 await s.card._answer();s.card._toggleMic();s.card._toggleMic();await settleNative();d.resolve({session_id:'old-native'});await settleNative();assert.equal(s.card._appMicSession,'new-native');assert.equal(app.stops[0].payload.session_id,'old-native');
});
test('native microphone permission failure stays in the app and reports a useful error',async()=>{
 const s=setup({deny:true}),app=nativeMic(s,{start:async()=>{throw {code:'microphone_denied'};}});
 await s.card._answer();await settleNative();assert.equal(s.card._micEnabled(),false);assert.equal(s.card._state,'answered');
 assert.match(s.node('mic-status').textContent,/iPhone Settings/);assert.equal(s.node('secure-link').hidden,true);assert.equal(app.stops.length,0);
});
test('app interruption stops only its matching microphone session',async()=>{
 const s=setup({deny:true});nativeMic(s);await s.card._answer();await settleNative();s.card._onAppStreamStopped({detail:{session_id:'unrelated',code:'interrupted'}});assert.equal(s.card._micEnabled(),true);
 s.card._onAppStreamStopped({detail:{session_id:'app-mic-1',code:'interrupted'}});assert.equal(s.card._micEnabled(),false);assert.equal(s.card._micWanted,false);assert.ok(s.card._pc);
});
test('backgrounding the app ends its native microphone and the owned conversation',async()=>{
 const s=setup({deny:true}),app=nativeMic(s);await s.card._answer();await settleNative();s.context.document.hidden=true;s.card._onVisibilityChanged();assert.equal(app.stops.length,1);assert.equal(s.card._micEnabled(),false);assert.equal(s.calls.at(-1)[2].entity_id,'button.stop');
});
test('secure browsers keep browser microphone capture even when an app bridge exists',async()=>{
 const s=setup(),app=nativeMic(s);await s.card._answer();assert.equal(s.requests(),1);assert.equal(app.messages.length,0);
});
test('a native stop error cannot prevent video cleanup and backend End',async()=>{
 const s=setup({deny:true}),app=nativeMic(s);await s.card._answer();await settleNative();app.external.fireMessage=()=>{throw new Error('bridge unavailable');};await s.card._dismiss();
 assert.equal(s.card._pc,null);assert.equal(s.calls.at(-1)[2].entity_id,'button.stop');
});

test('ring arriving during live viewing preserves the video peer and never acquires a microphone',async()=>{
 const s=setup();await s.card._view();const pc=s.card._pc;
 incoming(s,new Date().toISOString());assert.equal(s.card._pc,pc);assert.equal(s.card._state,'ringing');assert.equal(s.requests(),0);
});
test('a spectator closing a view never sends a global End',async()=>{
 const s=setup();await s.card._view();s.card._occupied=true;await s.card._dismiss();
 assert.equal(s.card._pc,null);assert.equal(s.calls.filter(c=>c[2].entity_id==='button.stop').length,0);
});
test('an occupied conversation is visible and disables Talk for spectators',async()=>{
 const s=setup();s.card._connected=true;s.hass.callWS=async()=>({occupied:true,owned_by_you:false,session_active:true,ring_pending:false});
 await s.card._pollHealth();assert.equal(s.node('answer-btn').disabled,true);assert.match(s.card._status,/another device/);assert.equal(s.requests(),0);
});
test('server ownership rejection never requests the browser microphone',async()=>{
 const s=setup();const transport=s.hass.callWS;s.hass.callWS=async msg=>{if(msg.action==='answer')throw new Error('Already answered elsewhere');return transport(msg);};
 await s.card._answer();assert.equal(s.requests(),0);assert.equal(s.card._owned,false);assert.match(s.card._status,/elsewhere/);
});

test('a rejected Talk upgrade preserves an existing receive-only video',async()=>{
 const s=setup();await s.card._view();const pc=s.card._pc;
 const transport=s.hass.callWS;s.hass.callWS=async msg=>{if(msg.action==='answer')throw new Error('Panel not ready');return transport(msg);};
 await s.card._answer();assert.equal(s.card._pc,pc);assert.equal(s.card._state,'viewing');assert.equal(s.requests(),0);assert.match(s.card._status,/Panel not ready/);
});
test('pending manual audio release shows a countdown rather than an unexplained connecting state',async()=>{
 const s=setup();s.card._connected=true;s.card._busy=true;s.card._state='connecting';
 s.hass.callWS=async()=>({answering:true,occupied:true,owned_by_you:true,session_active:false,manual_reopen_wait:12.4});
 await s.card._pollHealth();assert.match(s.card._status,/Waiting for entrance.*13 s/);
});

test('a hidden console defers notification Answer until its controls become visible',async()=>{
 const s=setup(),ring=new Date().toISOString();incoming(s,ring);notification(s,ring);
 s.card.getBoundingClientRect=()=>({width:0,height:0});await s.card._pollHealth();
 assert.equal(s.requests(),0);assert.equal(s.calls.length,0);assert.equal(new URL(s.context.window.location.href).searchParams.has('comelit_answer'),true);
 s.card.getBoundingClientRect=()=>({width:400,height:500});await s.card._pollHealth();
 assert.equal(s.requests(),1);assert.equal(s.card._state,'answered');
});

test('closing a receive-only view during offer setup unsubscribes late signaling without a global Stop',async()=>{
 const s=setup(),d=deferred(),started=deferred();let unsubscribed=0;
 s.hass.connection.subscribeMessage=async()=>{started.resolve();return d.promise;};
 const opening=s.card._view();await started.promise;s.card._leave();d.resolve(()=>{unsubscribed++;});await opening;
 assert.equal(unsubscribed,1);assert.equal(s.card._pc,null);assert.equal(s.requests(),0);assert.equal(s.calls.length,0);
});
