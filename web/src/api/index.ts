import { liveApi } from "./live";
import { mockApi } from "./mock";
import type { Api } from "./types";

/** `npm run dev` shows every screen with made-up data. The built app talks to the API. */
export const preview: boolean = import.meta.env.DEV;
export const api: Api = preview ? mockApi : liveApi;
