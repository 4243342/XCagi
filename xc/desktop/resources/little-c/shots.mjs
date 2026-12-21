// Rehearsal cues use audio time, so replay and seeking land on identical frames.
const ease=x=>x<=0?0:x>=1?1:x*x*x*(10+x*(6*x-15))
export function direction(){
  let mode='auto', invite=0, from, start, previous, exit=1, live=[1,0,0]
  function select(id){mode=id;from=previous;start=undefined}
  function stop(){live=[1,0,0];invite=0;select(mode)}
  let answering=false
  function sample(t,key,age,reply=false){
    if(reply!==answering){answering=reply;select(mode)}
    if(previous&&mode==='auto'&&((key==='wave'&&live[0]>0)||(key==='narrate'&&live[0]===0)))select('auto')
    if(key!=='idle')invite=0
    switch(key){
      case 'wave':case 'wink':live=[0,0,0];break
      case 'narrate':{
        const phase=age%14
        invite=ease((age-.4)/1.3)*(1-ease((age-2.8)/1.1))
        live=[1,ease((phase-4)/1.5)*(1-ease((phase-10)/1.5)),live[2]]
        break
      }
      case 'think':live=[ease(age/1.28),0,0];invite=ease((age-.73)/1.16);break
      case 'tilt':live=[1,ease((age-.56)/1.44),age];invite=1-ease((age-.08)/1.24);break
      case 'nod':live=[1,1,5];break
      case 'smile':live=[1-ease((age-1.24)/1.47),1-ease(age/1.1),5];break
      case 'bow':live=[exit*(1-ease(age/.91)),0,5];break
    }
    if(key!=='bow')exit=live[0]
    const target=answering||mode==='solo'?[0,0,live[2]]:mode==='present'?[1,0,live[2]]:mode==='demo'?[1,1,5]:live
    start??=t
    const q=ease((t-start)/.93)
    if(q===1||t<start)from=undefined
    const [show,focus,data,lift]=previous=from?[...target,invite].map((v,i)=>from[i]+(v-from[i])*q):[...target,invite]
    return {show,focus,data,invite:lift*show*(1-focus),turn:show*(1-focus*.73)}
  }
  return {sample,select,stop}
}
