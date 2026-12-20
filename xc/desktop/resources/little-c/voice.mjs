import { PitchDetector } from 'pitchy'

// Use the same trailing PCM window in Web Audio and the rehearsal timeline.
export function articulation(){
  let open=0,round=.35,pitch=0,base=0,mean=.09,detector
  return (samples,rate,dt)=>{
    let energy=0,treble=0,prev=samples[0]
    for(const v of samples){energy+=v*v;treble+=(v-prev)**2;prev=v}
    const rms=Math.sqrt(energy/samples.length)
    const slope=Math.sqrt(treble/(energy+.0001))*rate/24000
    const sibilant=Math.min(1,Math.max(0,(slope-.42)*2))
    const jaw=Math.min(1,Math.sqrt(Math.max(0,rms-.006)*4.9))*(1-.55*sibilant)
    const shape=rms<.012?.35:Math.min(1,Math.max(.05,(.239-slope)*5.6))
    const ease=(n,speed)=>n*(1-Math.exp(-speed*dt))
    open+=ease(jaw-open,jaw>open?43:29)
    round+=ease(shape-round,23)
    let inflection=0
    if(rms>.014&&samples.length>=256&&sibilant<.5){
      if(detector?.inputLength!==samples.length)detector=PitchDetector.forFloat32Array(samples.length)
      const [hz,clarity]=detector.findPitch(samples,rate)
      if(clarity>.84&&hz>100&&hz<540){
        base||=hz
        inflection=Math.tanh(3.3*Math.log(hz/base))
        base+=ease(hz-base,1.7)
      }
      mean+=ease(rms-mean,1.8)
    }
    pitch+=ease(inflection-pitch,13)
    return [open,round,pitch,Math.min(1,Math.max(0,rms/(mean+.01)-.78))]
  }
}
