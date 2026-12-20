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
  const weights={},entered={}
  /** @param {{mood?:string,text?:string,pitch?:number,force?:number,look?:number,horizon?:number}} [voice] */
  return (t,pose,voice={})=>{
    const {mood='auto',text='',pitch=0,force=0,look,horizon}=voice
    if(text!==previousText){inferred=intent(text);previousText=text;emphasis=0}
    const reset=last===undefined||t<last||t-last>.35
    if(reset){
      aimX=aimY=head=pressure=emphasis=0
      for(const id in entered)delete entered[id]
      for(const id in weights)delete weights[id]
    }
    if(text&&pitch>.33&&force>.6)emphasis=t+.52
    const neutral=text&&t<emphasis?'surprise':'calm'
    const name=mood==='auto'?(inferred&&inferred!=='calm'?inferred:neutral):mood
    const dt=reset?1:Math.min(.09,t-last)
    if(previous!==name||reset){entered[name]=t;previous=name}
    last=t
    pressure=approach(pressure,force,dt,force>pressure?19:5)
    // Outgoing expressions keep their own clock while their weight fades.
    const elapsed=id=>t-(entered[id]??-Infinity)
    const age=elapsed(name)
    const k=name==='surprise'?14:7
    for(const id of Object.keys(hints)){
      const target=id===name?1:0
      weights[id]=approach(weights[id]||0,target,dt,target?k:6)
    }
    const {joy,shy,surprise,curious,ponder,focus}=weights
    const react=(1-pose.chin)*(1-.68*pose.accent)
    const wide=react*surprise*(.5+.5*Math.exp(-Math.max(0,elapsed('surprise')-.32)*1.65))
    const peek=id=>weights[id]*Math.exp(-Math.max(0,elapsed(id)-1.08)*1.7)
    const up=peek('ponder'),away=peek('shy'),startle=peek('surprise')
    // Each fixation lasts longer than the saccade. Eyes lead the head.
    const step=Math.floor(Math.max(0,t)/2.37),scan=[0,-.6,.14,0,.7,-.18,0,.4][step%8]
    const side=look??(scan*(text ? .23 : .72)+.87*up-.84*away-.62*startle+.37*curious)
    const vertical=horizon??(.94*away-.62*up-.77*startle-.23*curious+.23*Math.sin(step*2.2))
    aimX=approach(aimX,Math.tanh(side)*react,dt,22)
    aimY=approach(aimY,Math.tanh(vertical)*react,dt,18)
    head=approach(head,aimX,dt,4.3)
    const blush=shy*react
    return {name,age,aimX,aimY,head,wide,blush,focus,curious,ponder,pressure,
      giggle:joy*Math.exp(-(((elapsed('joy')-.87)/.22)**2))*(1-pose.wink)*(1-pose.chin),
      spark:Math.min(1,.46*joy+.45*pressure+.44*wide),
      arch:react*(2.8*pitch+3*pressure+9*wide+3.4*joy-3.6*focus),
      warmth:Math.min(1,Math.max(pose.joy,.95*joy,.68*shy,.46*surprise)),
      roll:react*(.084*shy-.122*curious*(1-pose.tilt)+.097*ponder*(1-pose.think)-.045*wide),
      dip:react*(.105*away-.07*wide+.042*focus-.018*pitch+.035*pressure),
      shrug:react*(8*shy+6*wide+4*joy+3*pressure)}
  }
}
