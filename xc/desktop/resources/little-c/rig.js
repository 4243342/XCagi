import * as T from '../../node_modules/three/build/three.module.js'
import { facePainter } from './face.js'

const { sin, cos, exp, max, PI } = Math
const ramp = (a,b,t) => T.MathUtils.smoothstep(t,a,b)
const bump = (x,w) => exp(-((x/w)**2))


// Bind the drawing to a relief surface. The neck, clavicles and wrist have
// gradual joint weights; the eyes and mouth stay rigid relative to the skull.
function skin(map, w, h, bones, weight, depth) {
  const geo = new T.PlaneGeometry(w,h,70,94)
  const p = geo.attributes.position, ids = [], weights = []
  for (let i=0; i<p.count; i++) {
    const x=p.getX(i)+w/2, y=h/2-p.getY(i)
    p.setXYZ(i,x,-y,depth(x,y))
    ids.push(0,1,bones[2]?2:0,bones[3]?3:0)
    weights.push(...weight(x,y))
  }
  geo.setAttribute('skinIndex',new T.Uint16BufferAttribute(ids,4))
  geo.setAttribute('skinWeight',new T.Float32BufferAttribute(weights,4))
  map.colorSpace = T.SRGBColorSpace
  const mesh = new T.SkinnedMesh(geo,new T.MeshBasicMaterial({
    map, transparent:true, depthWrite:false, side:T.DoubleSide, forceSinglePass:true,
  }))
  mesh.frustumCulled = false
  mesh.add(bones[0])
  mesh.bind(new T.Skeleton(bones))
  return mesh
}
function bone(parent,x,y,z=0) {
  const b = new T.Bone()
  b.position.set(x,-y,z)
  parent?.add(b)
  return b
}

export async function makeHost(canvas) {
  const renderer = new T.WebGLRenderer({ canvas, alpha:true, antialias:true })
  const scene = new T.Scene(), camera = new T.OrthographicCamera(0,1,1,0,1,5000)
  camera.position.z=2200
  const loader = new T.TextureLoader()
  const [art,wave] = await Promise.all(['host','wave'].map(key=>loader.loadAsync('./little-c/'+key+'.png')))
  const face = facePainter(art.image), texture = new T.CanvasTexture(face.canvas)
  texture.generateMipmaps = false
  texture.minFilter = T.LinearFilter
  const body=bone(null,534,1220), head=bone(body,15,-608,60)
  const locks=bone(body,46,-495), ribbon=bone(head,-238,-160,-62)
  texture.colorSpace=T.SRGBColorSpace
  const model = skin(art,1086,1448,[body,head,locks,ribbon],(x,y)=>{
    const hair = ramp(680,1130,y) * ramp(285,470,Math.abs(x-568))
    const skull = (1-ramp(585,790,y))*(1-hair)
    const bow = skull*(1-ramp(220,360,x))*ramp(291,458,y)
    return [1-skull-hair,skull-bow,hair,bow]
  },(x,y)=>230*bump(x-601,343)*bump(y-367,309)+105*bump(x-554,395)*bump(y-1000,371))
  // Update only the animated face. Keep the original full portrait GPU-resident.
  model.material.onBeforeCompile=shader=>{
    shader.uniforms.faceMap={value:texture}
    shader.fragmentShader='uniform sampler2D faceMap;\n'+shader.fragmentShader.replace('#include <map_fragment>',`
      vec2 fc = (vMapUv * vec2(1086.,1448.) - vec2(492.,852.))/vec2(328.,270.);
      vec4 original = texture2D(map,vMapUv);
      float edge = min(min(fc.x,1.-fc.x),min(fc.y,1.-fc.y));
      diffuseColor *= mix(original, texture2D(faceMap,fc),smoothstep(0.,.035,edge));
    `)
  }
  scene.add(model)
  wave.colorSpace=T.SRGBColorSpace
  const elbow=bone(null,200,783), wrist=bone(elbow,13,-490)
  const arm=skin(wave,434,868,[elbow,wrist],
    (_,y)=>{const f=ramp(265,341,y);return [f,1-f,0,0]},
    (x,y)=>42*bump(x-205,85)*bump(y-492,417))
  arm.renderOrder=2
  // The sleeve terminates at the elbow. Scale about this joint, not the image origin.
  const hinge=new T.Group(),socket=new T.Vector3()
  hinge.scale.setScalar(1.24)
  wrist.scale.setScalar(1.065)
  arm.position.set(-200,783,0)
  hinge.add(arm)
  scene.add(hinge)
  function resize() {
    const w=canvas.clientWidth, h=canvas.clientHeight
    renderer.setPixelRatio(1)
    renderer.setSize(w,h,false)
    const wide=w>=h, height=wide?1190:1440
    const width=height*w/h, top=wide?78:165
    camera.left=534-width*(wide ? .685 : .49)
    camera.right=camera.left+width
    camera.top=top
    camera.bottom=top-height
    camera.updateProjectionMatrix()
  }
  resize()
  new ResizeObserver(resize).observe(canvas)
  let roll=0, velocity=0, last=0
  return function draw(t,pose,open,round,look=0,zoom=1) {
    const dt=Math.min(.04,Math.max(0,t-last))
    last=t
    const {beat,bow,chin,think,tilt,wink,smile,lift,joy,blink,glance,accent,handTime:u}=pose
    const gaze=1.1*sin(t*1.3)+glance*4+look*3.4+1.2*Math.tanh(7*sin(t*1.08))
    face.paint({ blink,wink,joy,open,round,gaze })
    texture.needsUpdate=true
    const breath=sin(t*1.74-.4)
    body.position.set(534+9*sin(t*.8)+bow*11,-1220+breath*7-bow*10,0)
    body.rotation.set(bow*.196,.045*sin(t*.82)*(1-bow),.014*sin(t*1.27)+tilt*.032-lift*.023+.035*think)
    const target=.033*sin(t*1.15)+.014*sin(t*2.48)+.182*think-.156*tilt+.085*lift+.064*accent+.028*smile+.052*chin
    head.rotation.set(.035*cos(t*1.6)+.134*beat+.116*chin-.11*think-.010*open,
      -.034+.052*look+.087*sin(t*.94)*(1-chin)-.14*think+.10*lift,target,'ZXY')
    head.position.y=608-17*beat-6*chin+2*breath
    velocity+=dt*((target-roll)*68-10*velocity)
    roll+=velocity*dt
    locks.rotation.x=-.094*bow
    ribbon.rotation.x=-.09*chin
    locks.rotation.z=.024*sin(t*1.29)+.49*(roll-target)
    ribbon.rotation.z=.06*sin(t*2.1)+.73*(roll-target)+.061*beat
    arm.visible=lift>0
    if (arm.visible) {
      const wavePhase=(u-.8)*8.6+1.8
      const settle=1-lift
      // Local shoulder to elbow offset follows the torso, with a small outward sweep.
      socket.set(-227-32*lift,-205+169*lift,315)
      hinge.position.copy(body.localToWorld(socket))
      const narrow=canvas.clientWidth<canvas.clientHeight
      const angle=(narrow?.012:.078)+(narrow?.031:.06)*sin(wavePhase-.75)
      const swing=(narrow?.19:.24)*sin(wavePhase-1.13)
      // Solve pitch from projected reach. A direct Euler interpolation whips
      // the wrist past the shoulder as the forearm turns towards the viewer.
      const pitch=Math.acos(.9856*lift-.37*settle)
      const follow=ramp(.36,.96,lift)
      elbow.rotation.set(pitch,.04*cos(u*5),angle*follow-.19*sin(PI*lift),'ZXY')
      wrist.rotation.set(.075*cos(u*6)*follow-.69*settle,.10*cos(u*4),swing*follow-.12*sin(PI*lift),'ZXY')
    }
    camera.position.x=canvas.clientWidth<canvas.clientHeight?-88*lift:0
    camera.zoom=zoom
    camera.position.y=(camera.top+camera.bottom)/2*(1-1/zoom)+360*(1-1/zoom)
    camera.updateProjectionMatrix()
    renderer.render(scene,camera)
  }
}
