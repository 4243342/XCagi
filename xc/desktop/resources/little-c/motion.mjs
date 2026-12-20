// In seconds. Eye and head cues can overlap an arm gesture. A bow needs both arms down.
const durations={wave:2.69,bow:2.32,nod:1.36,tilt:2.09,think:2.58,blink:.34,wink:.91,smile:1.53}
const lane=k=>['wave','bow'].includes(k)?'arm':['wink','blink','smile'].includes(k)?'eyes':'head'
const smooth=x=>{x=Math.max(0,Math.min(1,x));return x*x*(3-2*x)}
const envelope=(x,rise,hold,fall)=>smooth(x/rise)*(1-smooth((x-hold)/fall))
export function director(){
  let active={},pending={}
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
    for(const [chan,cue] of Object.entries(active))if(now-cue.start>=durations[cue.key])delete active[chan]
    for(const [chan,cue] of Object.entries(pending)){
      if(!cue.manual&&key!==cue.key){delete pending[chan];continue}
      if(active[chan])continue
      delete pending[chan]
      request(cue.key,cue.manual)
    }
    if(key!==previous||u<age-.05)request(key,false,previous===undefined?u:Math.min(u,.08))
    previous=key;age=u
    const at=k=>active[lane(k)]?.key===k?now-active[lane(k)].start:-10
    const wave=at('wave'),uBow=at('bow'),nod=at('nod')
    const lift=envelope(wave-.035,.75,1.69,.96)
    // Skip any spontaneous blink due while eye contact is returning after a bow.
    if(uBow>=0)resumeBlink=now-uBow+durations.bow+.55
    const bow=envelope(uBow-.14,.72,.94,1.11)
    const chin=envelope(uBow-.04,.67,1.04,1.15)
    const downcast=.38*envelope(uBow-.13,.46,1.03,.40)+.62*envelope(uBow-.45,.21,.66,.41)
    const think=envelope(at('think')-.15,.61,1.53,.93)
    const tilt=envelope(at('tilt'),.72,1.12,.95)
    const beat=envelope(nod-.10,.29,.32,.43)+.32*envelope(nod-.76,.22,.23,.33)
    const wink=envelope(at('wink')-.14,.132,.34,.195)
    const smile=envelope(at('smile'),.35,.85,.66)
    const phase=now%24.42
    const reflex=Math.max(...[1.93,5.52,9.18,12.45,16.23,23.6].map(t=>now-phase+t<resumeBlink&&now-phase+t>=resumeBlink-durations.bow-.55?0:envelope(phase-t,.09,.119,.15)))
    const blink=Math.max(.1*smile,downcast,envelope(at('blink'),.09,.119,.15),reflex*(1-envelope(at('wink'),.13,.56,.29))*(1-envelope(uBow,.18,1.98,.32)))
    return {lift,bow,chin,think,tilt,beat,wink,smile,blink,
      handTime:Math.max(0,wave),
      joy:Math.max(smile*.89,wink*.8,lift*.91,.29*tilt,.21*beat,.37*chin),
      glance:envelope(at('think'),.17,1.23,.31),
      accent:envelope(at('wink'),.30,.37,.52),
      focus:Math.max(envelope(at('think'),.96,1.4,1.14),envelope(at('wink'),.42,.45,.45)*.48)}
  }
  return {sample,request,clear(reset=false){
    previous=undefined
    pending={}
    if(reset){resumeBlink=-Infinity;active={}}
  }}
}
