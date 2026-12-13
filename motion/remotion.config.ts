import { Config } from '@remotion/cli/config';
Config.setPublicDir('../docs/brand');
Config.setChromiumOpenGlRenderer('swangle');
Config.setVideoImageFormat('png');
Config.setCrf(14);
Config.setConcurrency(2);
Config.setOverwriteOutput(true);
