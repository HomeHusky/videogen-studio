/**
 * VideoGen Studio Universal 3D / WebGL / Canvas2D Web SDK (Offline)
 * Provides deterministic RNG, pentatonic audio event capture (synthesized by audio.py),
 * safe-zone constants, procedural PBR textures, and 1-line Three.js + UnrealBloomPass studio setup.
 */
(function (global) {
  const PENTATONIC_HZ = [
    261.63, 293.66, 329.63, 392.00, 440.00,
    523.25, 587.33, 659.25, 783.99, 880.00,
    1046.50, 1174.66, 1318.51, 1567.98, 1760.00,
  ];

  const VG = {
    W: 1080,
    H: 1920,
    SAFE_TOP: 220,
    SAFE_BOTTOM: 1560,
    SAFE_LEFT: 60,
    SAFE_RIGHT: 940,
    PENTATONIC_HZ,
    time: 0,
    _audioEvents: [],
    _comboIdx: 0,

    resetAudio() {
      this.time = 0;
      this._audioEvents = [];
      this._comboIdx = 0;
    },

    setTime(t) {
      this.time = t;
    },

    emitNote(scaleIndex = null, duration = 0.13, wave = "marimba", volume = 0.28, pan = 0.0) {
      let idx;
      if (scaleIndex === null || scaleIndex === undefined) {
        idx = this._comboIdx % PENTATONIC_HZ.length;
        this._comboIdx += 1;
      } else {
        idx = Math.max(0, Math.min(PENTATONIC_HZ.length - 1, Math.floor(scaleIndex)));
      }
      this._audioEvents.push({
        time: this.time,
        freq: PENTATONIC_HZ[idx],
        duration,
        wave,
        volume,
        pan: Math.max(-1, Math.min(1, pan)),
      });
    },

    emitSfx(wave = "pop", freq = 180.0, duration = 0.12, volume = 0.35, pan = 0.0) {
      this._audioEvents.push({
        time: this.time,
        freq,
        duration,
        wave,
        volume,
        pan: Math.max(-1, Math.min(1, pan)),
      });
    },

    emitVictoryFanfare() {
      [5, 7, 9, 10].forEach((noteIdx, i) => {
        this._audioEvents.push({
          time: this.time + i * 0.09,
          freq: PENTATONIC_HZ[noteIdx],
          duration: 0.35,
          wave: "fanfare",
          volume: 0.38,
          pan: 0.0,
        });
      });
    },

    _flushAudio() {
      const out = this._audioEvents.slice();
      this._audioEvents = [];
      return out;
    },

    createRNG(seed) {
      let a = (seed >>> 0) || 1;
      return function () {
        a |= 0;
        a = (a + 0x6d2b79f5) | 0;
        let t = Math.imul(a ^ (a >>> 15), 1 | a);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
      };
    },

    createStudio3D(opts = {}) {
      if (!global.THREE) {
        throw new Error("THREE not loaded. Include /vendor/three.min.js before vg_web_sdk.js");
      }
      const THREE = global.THREE;
      const w = opts.width || VG.W;
      const h = opts.height || VG.H;
      const bgHex = opts.bg !== undefined ? opts.bg : 0x050507;

      const renderer = new THREE.WebGLRenderer({
        antialias: true,
        preserveDrawingBuffer: true,
        powerPreference: "high-performance",
      });
      renderer.setSize(w, h, false);
      renderer.setPixelRatio(1);
      renderer.shadowMap.enabled = opts.shadows !== false;
      renderer.shadowMap.type = THREE.PCFSoftShadowMap;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = opts.exposure || 1.15;
      renderer.outputEncoding = THREE.sRGBEncoding;

      const dom = renderer.domElement;
      dom.style.position = "fixed";
      dom.style.left = "0";
      dom.style.top = "0";
      dom.style.width = w + "px";
      dom.style.height = h + "px";
      document.body.style.margin = "0";
      document.body.style.overflow = "hidden";
      document.body.style.background = "#050507";
      document.body.appendChild(dom);

      const scene = new THREE.Scene();
      scene.background = new THREE.Color(bgHex);

      const camera = new THREE.PerspectiveCamera(opts.fov || 40, w / h, 0.1, 200);
      if (opts.cameraPos) camera.position.set(...opts.cameraPos);
      else camera.position.set(0, 14, 12);
      if (opts.lookAt) camera.lookAt(...opts.lookAt);
      else camera.lookAt(0, 0, 0);

      // 3-point PBR studio lighting
      const hemi = new THREE.HemisphereLight(0xfff5e6, 0x161822, opts.hemiIntensity ?? 0.65);
      scene.add(hemi);

      const key = new THREE.DirectionalLight(0xfff1dc, opts.keyIntensity ?? 1.75);
      key.position.set(6, 16, 8);
      if (opts.shadows !== false) {
        key.castShadow = true;
        key.shadow.mapSize.width = 2048;
        key.shadow.mapSize.height = 2048;
        key.shadow.camera.near = 1;
        key.shadow.camera.far = 45;
        const d = opts.shadowExtent || 12;
        key.shadow.camera.left = -d;
        key.shadow.camera.right = d;
        key.shadow.camera.top = d;
        key.shadow.camera.bottom = -d;
        key.shadow.bias = -0.0005;
      }
      scene.add(key);

      const rim = new THREE.DirectionalLight(0x88b4ff, opts.rimIntensity ?? 0.55);
      rim.position.set(-10, 9, -10);
      scene.add(rim);

      let composer = null;
      let bloomPass = null;
      if (opts.bloom !== false && THREE.EffectComposer && THREE.RenderPass && THREE.UnrealBloomPass) {
        composer = new THREE.EffectComposer(renderer);
        composer.addPass(new THREE.RenderPass(scene, camera));
        bloomPass = new THREE.UnrealBloomPass(
          new THREE.Vector2(w, h),
          opts.bloomStrength ?? 0.55,
          opts.bloomRadius ?? 0.35,
          opts.bloomThreshold ?? 0.78
        );
        composer.addPass(bloomPass);
      }

      return {
        renderer,
        scene,
        camera,
        keyLight: key,
        rimLight: rim,
        composer,
        bloomPass,
        render() {
          if (composer) composer.render();
          else renderer.render(scene, camera);
        },
      };
    },

    createWoodTexture(seed = 17, size = 512) {
      const c = document.createElement("canvas");
      c.width = size;
      c.height = size;
      const ctx = c.getContext("2d");
      const img = ctx.createImageData(size, size);
      const d = img.data;
      const rng = this.createRNG(seed);
      for (let y = 0; y < size; y++) {
        const ny = y / size;
        for (let x = 0; x < size; x++) {
          const nx = x / size;
          const warp = 0.02 * Math.sin(ny * 8 + 1.2) + 0.008 * Math.sin(ny * 22 + nx * 4);
          const gx = (nx + warp) * 34;
          const g =
            0.48 * Math.sin(gx * 2.1 + 0.6 * Math.sin(ny * 5 + nx * 10)) +
            0.32 * Math.sin(gx * 5.2 + 1.1) +
            0.20 * Math.sin(gx * 13.4);
          const v = Math.max(0, Math.min(1, 0.52 + 0.42 * g + (rng() - 0.5) * 0.06));
          const i = (y * size + x) * 4;
          d[i] = Math.round(32 + v * 62);
          d[i + 1] = Math.round(19 + v * 39);
          d[i + 2] = Math.round(12 + v * 24);
          d[i + 3] = 255;
        }
      }
      ctx.putImageData(img, 0, 0);
      const tex = new global.THREE.CanvasTexture(c);
      tex.wrapS = tex.wrapT = global.THREE.RepeatWrapping;
      tex.encoding = global.THREE.sRGBEncoding;
      return tex;
    },

    createRadialGlowTexture(innerHex = "#ffffff", outerHex = "#ff3311", size = 128) {
      const c = document.createElement("canvas");
      c.width = size;
      c.height = size;
      const ctx = c.getContext("2d");
      const grad = ctx.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
      grad.addColorStop(0, innerHex);
      grad.addColorStop(0.35, outerHex);
      grad.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, size, size);
      return new global.THREE.CanvasTexture(c);
    },

    /**
     * Game-Feel / Juice helper: Hitstop (50ms freeze on hit), Impact Frame (1-2 frame flash),
     * and Coyote Time (100ms grace window after leaving ledge).
     */
    createJuice(coyoteSec = 0.1) {
      let hitstop = 0;
      let impactFrames = 0;
      let impactColor = "rgba(255,255,255,0.52)";
      const coyoteMap = new Map();
      const flashEl = document.createElement("div");
      flashEl.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:999;display:none;";
      document.body.appendChild(flashEl);

      return {
        triggerHitstop(sec = 0.055) { hitstop = Math.max(hitstop, sec); },
        triggerImpactFrame(frames = 2, color = "rgba(255,255,255,0.52)") {
          impactFrames = Math.max(impactFrames, frames);
          impactColor = color;
        },
        consumeDt(dt) {
          if (hitstop > 0) { hitstop = Math.max(0, hitstop - dt); return 0; }
          return dt;
        },
        updateCoyote(id, grounded, dt) {
          coyoteMap.set(id, grounded ? coyoteSec : Math.max(0, (coyoteMap.get(id) || 0) - dt));
        },
        canCoyoteJump(id) { return (coyoteMap.get(id) || 0) > 0; },
        consumeCoyote(id) { coyoteMap.set(id, 0); },
        applyImpactFrame() {
          if (impactFrames > 0) {
            flashEl.style.display = "block";
            flashEl.style.background = impactColor;
            impactFrames -= 1;
          } else {
            flashEl.style.display = "none";
          }
        },
      };
    },
  };

  global.VG = VG;
})(window);
