import FFT from 'fft.js'
import { PitchDetector } from 'pitchy'

// Use the same trailing PCM window in Web Audio and the rehearsal timeline.
export function articulation(){
  let open=0,round=.35,pitch=0,base=0,mean=.09,detector
  let fft,windowed,hann,spectrum
  const clamp=v=>Math.min(1,Math.max(0,v))
  return (samples,rate,dt)=>{
    let energy=0
    for(const v of samples)energy+=v*v
    const rms=Math.sqrt(energy/samples.length)
    let jaw=0,shape=.35,sibilant=0
    if(rms>.006&&samples.length>=256){
      if(hann?.length!==samples.length){
        const n=2**Math.ceil(Math.log2(samples.length))
        fft=new FFT(n)
        hann=Float32Array.from(samples,(_,i)=>.5-.5*Math.cos(2*Math.PI*i/(samples.length-1)))
        windowed=new Float32Array(n)
        spectrum=new Float32Array(n*2)
      }
      for(let i=0;i<samples.length;i++)windowed[i]=samples[i]*hann[i]
      fft.realTransform(spectrum,windowed)
      // Relative spectral envelopes drive aperture and rounding independently of level.
      const bin=rate/windowed.length
      let low=0,body=0,front=0,hiss=0
      for(let i=Math.ceil(90/bin);i<=windowed.length/2&&i*bin<8100;i++){
        const hz=i*bin, magnitude=Math.sqrt(hz*(spectrum[2*i]**2+spectrum[2*i+1]**2))
        if(hz<500)low+=magnitude
        else if(hz<1750)body+=magnitude
        else if(hz<3250)front+=magnitude
        else hiss+=magnitude
      }
      const total=low+body+front+hiss+1e-6
      sibilant=clamp((hiss/total-.38)*2.3)
      shape=clamp((1.5*low+.46*body-1.7*front-.46*hiss)/total)
      const aperture=clamp(.54+(body+.48*low-.54*front)/total)
      jaw=clamp(Math.sqrt((rms-.006)*4.9))*aperture*(1-.74*sibilant)
    }
    const ease=(n,speed)=>n*(1-Math.exp(-speed*dt))
    open+=ease(jaw-open,jaw>open?37:27)
    round+=ease(shape-round,26)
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
    return [open,round,pitch,clamp(rms/(mean+.01)-.78)*(1-sibilant)]
  }
}
