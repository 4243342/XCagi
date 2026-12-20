// The same short PCM window drives rehearsal playback and the desktop analyser.
// Amplitude sets jaw opening. Spectral tilt separates rounded and spread sounds.
export function articulation(){
  let open=0,round=.35
  return (samples,rate,dt)=>{
    let energy=0,treble=0,prev=samples[0]
    for(const v of samples){energy+=v*v;treble+=(v-prev)**2;prev=v}
    const rms=Math.sqrt(energy/samples.length)
    const slope=Math.sqrt(treble/(energy+.0001))*rate/24000
    const sibilant=Math.min(1,Math.max(0,(slope-.42)*2))
    const jaw=Math.min(1,Math.sqrt(Math.max(0,rms-.006)*4.9))*(1-.55*sibilant)
    const shape=rms<.012?.35:Math.min(1,Math.max(.05,(.239-slope)*5.6))
    open+=(jaw-open)*(1-Math.exp(-dt*(jaw>open?43:29)))
    round+=(shape-round)*(1-Math.exp(-dt*23))
    return [open,round]
  }
}
