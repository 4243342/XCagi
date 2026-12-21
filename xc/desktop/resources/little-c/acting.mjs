// Pick the acting direction for each short line. Explicit operator cues win.
const hints={
  shy:/害羞|脸红|夸我|不好意思|难为情|腼腆|第一次见面/,
  surprise:/哇|天哪|居然|没想到|竟然|惊喜|真的[有是]|太神奇/,
  focus:/认真|请注意|留意|小心|务必|别忘了|第一步|我来操作|核对|确认|错误|失败/,
  ponder:/想想|想一想|思考|考虑|让我看|想看我|琢磨|^嗯/,
  curious:/[？?]|怎么|什么呢|咦|难道|会不会/,
  joy:/开心|欢迎|你好|见到你|好呀|谢谢|太好|恭喜|哈哈|好棒|成功/
}
export function intent(text){
  if(/不开心|别担心|不能|不可以|抱歉|没成功|不太好/.test(text))return 'focus'
  return Object.keys(hints).find(k=>hints[k].test(text))||'calm'
}
export function linesFor(text){
  const lines=text.match(/[^。！？!?]{1,20}[。！？!?]*|[。！？!?]+/gu)||[text]
  let total=0
  const beats=lines.map(line=>({line,end:total+=Array.from(line).length+1}))
  return ratio=>(beats.find(b=>b.end>ratio*total)||beats.at(-1)).line
}
const approach=(v,target,dt,k)=>target+(v-target)*Math.exp(-dt*k)
export function performer(){
  let last,previous,emphasis=0,aimX=0,aimY=0,pressure=0,head=0,previousText='',inferred
  let weights={},entered={},grin=1,attack=-Infinity
  /** @param {{mood?:string,text?:string,pitch?:number,force?:number,look?:number,horizon?:number}} [voice] */
  return (t,pose,voice={})=>{
    const {mood='auto',text='',pitch=0,force=0,look,horizon}=voice
    if(text!==previousText){inferred=intent(text);previousText=text;emphasis=0}
    const reset=last===undefined||t<last||t-last>.35
    if(reset){
      aimX=aimY=head=pressure=emphasis=0
      entered={};weights={};attack=-Infinity
    }
    if(text&&pitch>.62&&force>.83)emphasis=t+.37
    const neutral=text&&t<emphasis?'surprise':'calm'
    const name=mood==='auto'?(inferred&&inferred!=='calm'?inferred:neutral):mood
    const dt=reset?1:Math.min(.09,t-last)
    if(previous!==name||reset){
      entered[name]=t;previous=name
      if(name==='joy')grin=mood==='auto'?0:1
    }
    last=t
    if(text&&force>.54&&pressure<.24&&t-attack>.9)attack=t
    pressure=approach(pressure,force,dt,force>pressure?10:4.2)
    // Outgoing expressions keep their own clock while their weight fades.
    const elapsed=id=>t-(entered[id]??-Infinity)
    const k=name==='surprise'?14:7
    for(const id of Object.keys(hints)){
      const target=id===name?1:0
      weights[id]=approach(weights[id]||0,target,dt,target?k:6)
    }
    const {joy,shy,surprise,curious,ponder,focus}=weights
    const react=(1-pose.chin)*(1-.68*pose.accent)
    const wide=react*surprise*(.36+.64*Math.exp(-Math.max(0,elapsed('surprise')-.32)*1.65))
    const peek=id=>weights[id]*Math.exp(-Math.max(0,elapsed(id)-1.08)*1.7)
    const up=peek('ponder'),away=peek('shy'),startle=peek('surprise')
    // Each fixation lasts longer than the saccade. Eyes lead the head.
    const step=Math.floor(Math.max(0,t)/2.37),scan=[0,-.6,.14,0,.7,-.18,0,.4][step%8]
    const side=look??(scan*(text ? .14 : .47)+.65*up-.59*away-.44*startle+.21*curious)
    const vertical=horizon??(.74*away-.67*up-.46*startle-.19*curious+.14*Math.sin(step*2.2))
    aimX=approach(aimX,Math.tanh(side)*react,dt,22)
    aimY=approach(aimY,Math.tanh(vertical)*react,dt,18)
    head=approach(head,aimX,dt,4.3)
    // A single small nod follows a phrase attack. Suppress it under a directed gesture.
    const phase=t-attack
    const accent=(Math.exp(-(((phase-.19)/.145)**2))-.44*Math.exp(-(((phase-.45)/.21)**2)))
      *react*(1-Math.max(pose.beat,pose.tilt,pose.think,pose.lift))
    const blush=shy*react
    return {name,age:elapsed(name),aimX,aimY,head,wide,blush,focus,curious,ponder,pressure,
      giggle:joy*Math.exp(-(((elapsed('joy')-.87)/.24)**2))*(1-pose.wink)*(1-pose.chin)*grin,
      spark:Math.min(1,.46*joy+.45*pressure+.44*wide),
      arch:react*(2.8*pitch+3*pressure+9*wide+3.4*joy-3.6*focus),
      warmth:Math.min(1,Math.max(pose.joy,.95*joy,.68*shy,.46*surprise)),
      roll:react*(.047*shy-.066*curious*(1-pose.tilt)+.055*ponder*(1-pose.think)-.026*wide),
      dip:react*(.071*away-.045*wide+.029*focus-.009*pitch+.008*pressure)+.027*accent,
      shrug:react*(5*shy+4*wide+3*joy+1.6*pressure)-1.6*accent}
  }
}
