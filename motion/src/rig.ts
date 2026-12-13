// Rest coordinates are pixels on the approved 1672 × 941 plate, Y down.
// Sculpt depth before posing. The camera only sees the front of the set.
export const vertexShader = `
uniform float beat;
varying vec2 rest;
varying float light;
float bell(float x){ return exp(-x*x); }
float pulse(float t,float width){return bell((beat-t)/width);}
float weight(vec2 center, vec2 radius){
  return 1.-smoothstep(.45,1.22,length((rest-center)/radius));
}
mat2 spin(float a){return mat2(cos(a),sin(a),-sin(a),cos(a));}
vec3 joint(vec2 center,vec2 radii,float roll,float yaw,float rise){
  vec2 d=rest-center;
  vec2 q=d/radii;
  float h=sqrt(max(.0,1.-dot(q,q)))*radii.y*.68;
  vec3 point=vec3(d,h);
  point.xz=spin(yaw)*point.xz;
  point.xy=spin(roll)*point.xy;
  point.y-=rise;
  return (point-vec3(d,0.))*weight(center,radii);
}
float hop(float delay){
  float t=(beat-4.93-delay)/.61;
  return 4.*clamp(t,0.,1.)*clamp(1.-t,0.,1.)-.21*bell((t+.13)/.12)-.14*bell((t-1.1)/.12);
}
void main(){
  rest=vec2(uv.x*1672.,941.-uv.y*541.);
  float phase=beat*.8975979;
  float look=pulse(1.1,.48);
  float nod=pulse(2.98,.24);
  float blue=pulse(1.95,.4);
  vec3 pose=vec3(0.);
  // Stagger the beats so only one character leads at a time.
  pose+=joint(vec2(404,587),vec2(207,124),.075*blue,-.085*blue,5.*sin(phase*2.)+29.*hop(.08)+10.*blue);
  pose+=joint(vec2(505,756),vec2(161,102),.115*look,.11*look,18.*look+17.*hop(.16)+3.*sin(phase*3.));
  pose+=joint(vec2(1201,549),vec2(178,123),-.058*pulse(3.72,.38),.06*sin(phase),4.*sin(phase*2.)+24.*hop(.23));
  pose+=joint(vec2(1261,761),vec2(187,111),.08*sin(phase*4.)*pulse(4.28,.7),-.1*pulse(4.3,.3),5.*sin(phase*3.)+26.*hop(.31));
  pose+=joint(vec2(771,593),vec2(191,145),.085*nod-.055*look,-.12*nod,4.*sin(phase*2.)-12.*nod+21.*hop(.03));
  pose+=joint(vec2(657,501),vec2(99,94),.18*pulse(.66,.16)-.1*pulse(.88,.15),0.,10.*hop(.14));
  pose+=joint(vec2(798,752),vec2(96,69),-.16*nod,-.19*nod,10.*nod);
  // Anchor the front dunes and the paper. Give the centre of the card a slight tap.
  float paper=weight(vec2(990,760),vec2(157,204));
  pose*=1.-smoothstep(839.,905.,rest.y);
  pose*=1.-.9*paper;
  pose.y+=paper*4.*pulse(3.,.1);
  light=.022*sin(phase+rest.x*.005)*pose.z/100.;
  gl_Position=projectionMatrix*modelViewMatrix*vec4(position+vec3(pose.x,-pose.y,pose.z),1.);
}
`;

export const fragmentShader = `
uniform sampler2D art;
uniform float beat;
varying vec2 rest;
varying float light;
vec3 wool(vec2 p){return texture2D(art,vec2(p.x/1672.,1.-p.y/941.)).rgb;}
float dist(vec2 p,vec2 a,vec2 b){
 vec2 d=b-a;
 return length(p-a-d*clamp(dot(p-a,d)/dot(d,d),0.,1.));
}
void main(){
 vec3 c=wool(rest);
 // Suppress poster lettering and glass outside the lower set.
 float cut=rest.x<479.?470.:412.;
 cut+=smoothstep(1201.,1230.,rest.x)*34.;
 if(rest.x>478. && rest.x<529.)cut=474.+smoothstep(487.,515.,rest.x)*12.;
 c*=smoothstep(cut,cut+6.,rest.y);
 for(int i=0;i<3;i++){
   vec2 q=rest+vec2(float(i)*24.5,-float(i)*72.);
   float d=min(dist(q,vec2(1041.,656.),vec2(1055.,679.)),dist(q,vec2(1055.,679.),vec2(1098.,640.)));
   float t=beat-(1.+float(i));
   float show=smoothstep(-.057,.057,t-(q.x-1040.)*.003)*(1.-smoothstep(6.38,6.83,beat));
   float cover=1.-smoothstep(11.,20.,d);
   // Project the blank paper stock between rows into the unrevealed tick.
   vec2 paper=vec2(941.+mod(rest.x,30.),681.+mod(rest.y,10.));
   c=mix(c,wool(paper)*vec3(1.,1.01,1.01),cover*(1.-show));
   c+=vec3(.32,.37,.06)*exp(-pow(abs(t-.17)*8.,2.))*exp(-d*.042);
 }
 gl_FragColor=vec4(c*(1.+light),1.);
}
`;
