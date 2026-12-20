import { director } from './motion.mjs'
const motion = director()
import { makeHost } from './rig.js'

const line = document.querySelector('#line'), greeting = line.textContent
const bars = [...document.querySelectorAll('#bars b')]
const stars = Array.from({length:38}, (_,i) => {
  const star = document.createElement('b')
  star.style.cssText = 'left:'+((i*71.7+4)%100)+'%;top:'+((i*37.5+5)%95)+'%;width:'+(.42+i%6*.22)+'vw;aspect-ratio:1'
  document.querySelector('#stars').append(star)
  return star
})
const host = makeHost(document.querySelector('canvas'))
window.stageReady = host.then(() => true, () => false)
const draw = await host.catch(error => {
  line.textContent = '舞台加载失败，请检查模型文件和 WebGL 2 支持'
  throw error
})
let current, last = 0, level = 0, round = 0
function render(t, voice, shape) {
  draw(t,motion.sample(t,'idle',t),voice,shape)
  bars.forEach((bar,i) => bar.style.transform='scaleY('+(.16+.07*(i%3)+voice*(.53+.21*Math.sin(19*t+i*1.9)))+')')
  stars.forEach((star,i) => {
    star.style.opacity=.5+.43*Math.sin(i+1.6*t)
    star.style.transform='translateY('+1.6*Math.sin(t*.6+i)+'vh) rotate('+18*Math.cos(t+i)+'deg)'
  })
}
function tick(ms) {
  if (ms-last>1000/55) {
    const dt=Math.min(.1,(ms-last)*.001)
    last=ms
    let rms=0, brightness=0
    if (current) {
      const {audio,analyser,samples,spectrum,lines}=current
      if (audio.duration > 0) line.textContent=lines[Math.min(lines.length-1,Math.floor(audio.currentTime/audio.duration*lines.length))]
      analyser.getFloatTimeDomainData(samples)
      analyser.getByteFrequencyData(spectrum)
      for (const sample of samples) rms+=sample*sample
      rms=Math.sqrt(rms/samples.length)
      for (let i=25; i<80; i++) brightness+=spectrum[i]
    }
    const target=taper(rms)
    level+=(target-level)*(1-Math.exp(-dt*(target>level?42:21)))
    round+=(Math.max(0,1-brightness/4400)-round)*(1-Math.exp(-dt*14))
    render(ms/1000,level,round)
  }
  requestAnimationFrame(tick)
}
function taper(rms) { return Math.min(1,Math.sqrt(Math.max(0,rms-.006)*5.2)) }
window.gesture = name => { if (name === 'idle') motion.clear(); else motion.request(name) }
window.silence = () => {
  current?.finish('stopped')
  window.gesture('idle')
}
window.narrate = (text, uri, gesture) => new Promise(resolve => {
  current?.finish('stopped')
  const audio = new Audio(uri)
  const context = new AudioContext(), analyser = context.createAnalyser()
  analyser.fftSize=1024
  context.createMediaElementSource(audio).connect(analyser).connect(context.destination)
  function finish(state) {
    if (current?.audio !== audio) return
    current = null
    audio.pause()
    context.close()
    line.textContent = greeting
    resolve(state)
  }
  const lines = text.match(/.{1,22}(?:[，。！？、；]|$)|.{1,22}/gu) || [text]
  current = {audio, finish, analyser, lines, samples:new Float32Array(analyser.fftSize), spectrum:new Uint8Array(analyser.frequencyBinCount)}
  audio.onended = () => finish('ended')
  audio.onerror = () => finish('error')
  audio.onplaying = () => {
    line.textContent = lines[0]
    if (gesture) window.gesture(gesture)
  }
  context.resume().then(() => audio.play()).catch(() => finish('error'))
})
requestAnimationFrame(tick)
