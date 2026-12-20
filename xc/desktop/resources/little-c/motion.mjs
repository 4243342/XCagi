// In seconds. Eye and head cues can overlap an arm gesture. A bow needs both arms down.
const durations={wave:2.69,bow:2.32,nod:1.36,tilt:2.09,think:2.58,blink:.34,wink:.91,smile:1.53}
const lane=k=>['wave','bow'].includes(k)?'arm':['wink','blink','smile'].includes(k)?'eyes':'head'
const smooth=x=>{x=Math.max(0,Math.min(1,x));return x*x*(3-2*x)}
function envelope(x,rise,hold,fall){
  return smooth(x/rise)*(1-smooth((x-hold)/fall))
}
export function director(){
  const active={},pending={}
  let previous,age=-1,now=0
  function request(key,manual=true,offset=0){
    if(!durations[key])return
    const channel=lane(key)
    const next={key,manual,start:now-offset}
    const conflict=channel==='head'&&active.arm?.key==='bow'||key==='bow'&&active.head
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
    if(key!==previous||u<age-.05)request(key,false,Math.min(u,.08))
    previous=key;age=u
    const at=k=>active[lane(k)]?.key===k?now-active[lane(k)].start:-10
    const wave=at('wave')
    const lift=envelope(wave,.82,1.86,.82)
    const uBow=at('bow')
    const bow=envelope(uBow-.13,.76,1.02,1.06)
    const chin=envelope(uBow,.71,1.13,1.08)
    const downcast=.38*envelope(uBow-.13,.46,1.03,.40)+.62*envelope(uBow-.45,.21,.66,.41)
    const think=envelope(at('think')-.10,.55,1.79,.66)
    const tilt=envelope(at('tilt'),.64,1.3,.74)
    const nod=at('nod')
    const beat=envelope(nod-.10,.31,.34,.31)+.58*envelope(nod-.69,.28,.31,.31)
    const wink=envelope(at('wink')-.08,.14,.54,.24)
    const smile=envelope(at('smile'),.32,.97,.52)
    const phase=now%24.42
    const reflex=Math.max(...[1.8,5.9,9.6,14.1,17.91,23.6].map(t=>envelope(phase-t,.09,.119,.15)))
    const blink=Math.max(.17*smile,downcast,envelope(at('blink'),.09,.119,.15),reflex*(1-smooth(wink*4))*(1-envelope(uBow,.18,1.98,.32)))
    return {lift,bow,chin,think,tilt,beat,wink,smile,blink,
      handTime:Math.max(0,wave),
      joy:Math.max(smile,wink*.72,lift*.86),
      glance:envelope(at('think'),.23,1.67,.52),
      accent:envelope(at('wink'),.30,.37,.52),
      focus:Math.max(envelope(at('think'),.96,1.4,1.14),envelope(at('wink'),.42,.45,.45)*.48)}
  }
  return {sample,request,clear(){previous=undefined;for(const k of Object.keys(pending))delete pending[k]}}
}
