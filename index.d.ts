/**
 * @smilintux/skmemory - TypeScript type definitions
 */

export declare const VERSION: string;
export declare const PYTHON_PACKAGE: string;

export declare function checkInstalled(): boolean;
/** Run the Python CLI; `args` as an array (preferred) or a whitespace-separated string. */
export declare function run(args?: string[] | string): string;
