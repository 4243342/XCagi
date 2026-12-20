// In seconds. Eye and head cues can overlap an arm gesture. A bow needs both arms down.
const durations={wave:2.69,bow:2.32,nod:1.36,tilt:2.09,think:2.58,blink:.34,wink:.91,smile:1.53}
const lane=k=>['wave','bow'].includes(k)?'arm':['wink','blink','smile'].includes(k)?'eyes':'head'
const smooth=x=>{x=Math.max(0,Math.min(1,x));return x*x*(3-2*x)}
function envelope(x,rise,hold,fall){
  return smooth(x/rise)*(1-smooth((x-hold)/fall))
}
export function director(){
  const active={},pending={}
  let previous,age=-1,now=0,resumeBlink=-Infinity
  function request(key,manual=true,offset=0){
    if(!durations[key])return
    const channel=lane(key)
    const next={key,manual,start:now-offset}
    const conflict=(channel==='head'||key==='wink')&&active.arm?.key==='bow'||
      key==='bow'&&(active.head||active.eyes?.key==='wink')
    if(!active[channel]&&!conflict)active[channel]=next
    else if(manual||!pending[channel]?.manual)pending[channel]=next
  }
  function sample(time,key,u){
    now=time
    for(const chan of Object.keys(active)){
      const cue=active[chan]
      if(now-cue.start>=durations[cue.key])delete active[chan]
    }
    for(const chan of Object.keys(pending)){
      const cue=pending[chan]
      if(!cue.manual&&key!==cue.key){delete pending[chan];continue}
      if(active[chan])continue
      delete pending[chan]
      request(cue.key,cue.manual)
    }
    if(key!==previous||u<age-.05)request(key,false,previous===undefined?u:Math.min(u,.08))
    previous=key;age=u
    const at=k=>active[lane(k)]?.key===k?now-active[lane(k)].start:-10
    const wave=at('wave')
    const lift=envelope(wave,.86,1.74,.92)
    const uBow=at('bow')
    // Skip any spontaneous blink due while eye contact is returning after a bow.
    if(uBow>=0)resumeBlink=now-uBow+durations.bow+.55
    const bow=envelope(uBow-.13,.76,1.02,1.06)
    const chin=envelope(uBow,.71,1.13,1.08)
    const downcast=.38*envelope(uBow-.13,.46,1.03,.40)+.62*envelope(uBow-.45,.21,.66,.41)
    const think=envelope(at('think')-.15,.61,1.53,.93)
    const tilt=envelope(at('tilt'),.72,1.12,.95)
    const nod=at('nod')
    const beat=envelope(nod-.10,.31,.34,.31)+.58*envelope(nod-.69,.28,.31,.31)
    const wink=envelope(at('wink')-.10,.132,.40,.22)
    const smile=envelope(at('smile'),.35,.85,.66)
    const phase=now%24.42
    const reflex=Math.max(...[2.31,5.68,9.38,13.54,17.64,23.6].map(t=>now-phase+t<resumeBlink&&now-phase+t>=resumeBlink-durations.bow-.55?0:envelope(phase-t,.09,.119,.15)))
    const blink=Math.max(.13*smile,downcast,envelope(at('blink'),.09,.119,.15),reflex*(1-smooth(wink*4))*(1-envelope(uBow,.18,1.98,.32)))
    return {lift,bow,chin,think,tilt,beat,wink,smile,blink,
      handTime:Math.max(0,wave),
      joy:Math.max(smile*.89,wink*.8,lift*.91,.29*tilt,.21*beat,.37*chin),
      glance:envelope(at('think'),.17,1.23,.31),
      accent:envelope(at('wink'),.30,.37,.52),
      focus:Math.max(envelope(at('think'),.96,1.4,1.14),envelope(at('wink'),.42,.45,.45)*.48)}
  }
  return {sample,request,clear(reset=false){
    previous=undefined
    for(const k of Object.keys(pending))delete pending[k]
    if(reset){resumeBlink=-Infinity;for(const k of Object.keys(active))delete active[k]}
  }}
}
