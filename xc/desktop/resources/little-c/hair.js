import * as T from '../../node_modules/three/build/three.module.js'

// Masks and roots are in the original portrait's coordinates. Only the fine
// silhouette is cut away completely. Leave a seam allowance behind the locks.
const parts=[
  ['crown',395,0,350,142,'M404 106Q590 24 739 100V0H404Z',0,-1,20,18],
  ['left',0,570,355,878,'M0 570H308Q303 674 188 777C130 861 208 972 203 1062Q178 1149 166 1448H0Z',-1,1,54,6],
  ['right',753,619,333,829,'M753 619L1086 619V1448H944Q969 1239 911 1110Q870 1045 918 949L930 881Q905 733 775 709Z',1,1,49,7],
  ['temple',788,273,144,405,'M817 276H932V678H801Q855 579 838 519Q876 430 817 276Z',1,1,24,10],
  ['forelock',608,287,157,174,'M695 299Q704 362 629 403Q663 395 691 362Q661 431 614 432Q636 439 664 426Q642 446 616 444Q642 454 688 423Q660 451 628 454Q712 448 757 333L750 295Z',0,1,12,16],
  ['cheek',486,385,112,140,'M494 406Q498 491 584 513Q524 489 523 407Z',0,1,12,17],
  ['curl',368,543,250,758,'M385 552Q389 665 481 738Q576 783 518 962C504 1006 410 1084 478 1166Q527 1219 587 1179Q505 1212 493 1117C481 1000 624 1000 589 857Q576 719 456 617Z',0,1,41,8],
]
const strands=[
  ['halo',274,18,485,258,'M305 251C399 81 578 -31 694 63Q734 97 702 168C739 99 706 34 629 35Q468 18 305 251',0,-1,24,15],
  ['fringe',495,190,224,288,'M698 202Q678 401 559 414C636 415 683 332 698 202 M704 221Q693 420 586 451C659 436 708 333 704 221',0,1,15,14],
  ['ear',293,348,190,299,'M466 367C350 470 477 523 305 626C486 523 357 468 466 367',0,1,29,11],
  ['back',708,613,290,692,'M724 621C904 724 753 1020 908 1147Q975 1203 965 1286Q988 1211 914 1141C769 1009 920 702 724 621',0,1,54,6.4],
  ['ribbonL',60,485,340,520,'M382 496C308 705 133 588 93 783Q69 907 182 937Q70 899 101 787C146 603 316 708 382 496 M365 547C251 710 133 599 69 811C125 607 251 704 365 547',0,1,70,7.3],
  ['ribbonR',740,480,268,476,'M811 497C722 653 956 675 968 810Q976 884 903 919Q982 881 975 809C962 664 731 653 811 497 M801 529C809 672 1003 704 994 806C1009 699 811 669 801 529',0,1,69,8.2],
  ['tendril',308,486,232,522,'M390 502C412 680 514 708 379 846Q290 944 418 990Q307 946 388 851C519 714 416 673 390 502 M414 590Q545 751 388 921Q536 761 414 590',0,1,61,8.7],
  ['wisp',644,535,259,466,'M774 565C646 765 886 762 815 948C900 753 656 765 774 565 M741 605C710 814 912 722 883 933C920 725 714 806 741 605',0,1,52,9.3],
]
function sheet(w,h){
  const c=document.createElement('canvas')
  c.width=w;c.height=h
  return c.getContext('2d')
}
export function splitHair(source){
  const base=sheet(source.width,source.height)
  base.drawImage(source,0,0)
  const locks=parts.concat(strands).map(([name,x,y,w,h,d,side,dir,reach,hz],i)=>{
    const path=new Path2D(d), tile=sheet(w,h)
    tile.translate(-x,-y)
    const filament=i>=parts.length
    if(filament){
      const silk=tile.createLinearGradient(x,y,x+w,y+h)
      ;['#af93d56b','#fbeafff5','#c6a6ead9','#ecd9fff3','#bc98d67a'].forEach((color,j)=>silk.addColorStop(j/4,color))
      tile.fillStyle=silk;tile.strokeStyle='#a686c480';tile.lineWidth=.9
      tile.shadowColor='#48317f50';tile.shadowBlur=5;tile.shadowOffsetY=3
      tile.fill(path);tile.shadowBlur=0;tile.shadowOffsetY=0;tile.stroke(path)
      tile.save();tile.clip(path);tile.translate(2,1);tile.lineWidth=1.3;tile.strokeStyle='#fff9ff96';tile.stroke(path);tile.restore()
    }else{
      tile.save();tile.clip(path);tile.drawImage(source,0,0);tile.restore()
    }
    const fade=dir<0?Math.min(42,h*.36):Math.min(72,h*.21)
    const root=dir<0?y+h:y
    const veil=tile.createLinearGradient(0,root,0,root+dir*fade)
    veil.addColorStop(0,'#0000');veil.addColorStop(1,'#000')
    tile.globalCompositeOperation='destination-in'
    tile.fillStyle=veil;tile.fillRect(x,y,w,h)
    base.save()
    base.beginPath();base.rect(x,y+(dir>0?fade:0),w,h-fade);base.clip()
    if(!filament&&(side||dir<0)){
      base.globalCompositeOperation='destination-out'
      base.translate(side*reach*.88,dir<0?-8:0)
      base.fill(path)
    }else if(!filament){
      const under=base.createLinearGradient(0,y,0,y+h)
      const colors=name==='curl'?['#baa3d8','#d6caeb','#e3dbf6','#d5c6e9']:['#d5b7de','#ffdee6','#ffe3eb','#ffe4ed']
      colors.forEach((color,j)=>under.addColorStop(j/3,color))
      base.fillStyle=under;base.filter='blur(2.7px)';base.fill(path)
    }
    base.restore()
    const map=new T.CanvasTexture(tile.canvas)
    map.colorSpace=T.SRGBColorSpace
    let position=0,speed=0,tip=0,drift=0
    return {name,map,x,y,w,h,dir,update(t,dt,turn,bend,wind=1){
      const breeze=(.88+.21*Math.sin(.83*t))*.44*Math.sin(2.37*t+i*.58)+.22*Math.sin(3.94*t-i*.31)+.47*Math.sin(1.11*t)
      const target=wind*breeze*(filament?.74:.54)-turn+side*bend*.28
      // Integrate mid-length and tip separately so the wave travels away from the root.
      for(let left=dt;left>0;left-=1/120){
        const step=Math.min(left,1/120)
        speed+=((target-position)*hz*hz-1.25*hz*speed)*step
        position+=speed*step
        drift+=((position-tip)*hz*hz-1.42*hz*drift)*step
        tip+=drift*step
      }
      this.weights[0]=reach*Math.tanh(tip)
      this.weights[1]=reach*.12*wind*Math.sin(t*2.63+i)*(.7+bend)
      this.weights[2]=reach*(.47*Math.tanh(position-tip)+wind*(filament?.18:.081)*Math.sin(3.4*t+i))
    }}
  })
  return {base:base.canvas,locks}
}
