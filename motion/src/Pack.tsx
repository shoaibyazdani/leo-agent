import React, { useLayoutEffect, useRef } from 'react';
import {
  cancelRender,
  continueRender,
  delayRender,
  staticFile,
} from 'remotion';
import * as THREE from 'three';
import { vertexShader, fragmentShader } from './rig';

export const plate = staticFile('announcement.png');

export const Pack: React.FC<{ seconds: number; width: number }> = ({
  seconds,
  width,
}) => {
  const canvas = useRef<HTMLCanvasElement>(null);
  const sceneRef = useRef<{ draw: (time: number) => void } | null>(null);
  useLayoutEffect(() => {
    const handle = delayRender('Load felt set');
    let disposed = false;
    const renderer = new THREE.WebGLRenderer({
      canvas: canvas.current!,
      preserveDrawingBuffer: true,
    });
    renderer.setSize(width, Math.round((width * 541) / 1672), false);
    const scene = new THREE.Scene();
    const camera = new THREE.OrthographicCamera(
      -836,
      836,
      270.5,
      -270.5,
      1,
      2000,
    );
    camera.position.z = 1000;
    const geometry = new THREE.PlaneGeometry(1672, 541, 320, 108);
    const texture = new THREE.TextureLoader().load(
      plate,
      () => {
        if (disposed) return;
        sceneRef.current?.draw(seconds);
        continueRender(handle);
      },
      undefined,
      (err) => {
        if (!disposed) cancelRender(new Error(String(err)));
      },
    );
    texture.minFilter = THREE.LinearFilter;
    texture.generateMipmaps = false;
    const material = new THREE.ShaderMaterial({
      vertexShader,
      fragmentShader,
      uniforms: { beat: { value: seconds }, art: { value: texture } },
    });
    scene.add(new THREE.Mesh(geometry, material));
    sceneRef.current = {
      draw: (time) => {
        material.uniforms.beat.value = time;
        renderer.render(scene, camera);
      },
    };
    return () => {
      disposed = true;
      sceneRef.current = null;
      geometry.dispose();
      material.dispose();
      texture.dispose();
      renderer.dispose();
      continueRender(handle);
    };
  }, [width]);
  useLayoutEffect(() => sceneRef.current?.draw(seconds), [seconds]);
  return (
    <canvas
      ref={canvas}
      style={{ display: 'block', width: '100%', height: '100%' }}
    />
  );
};
