import * as vscode from 'vscode';
import * as path from 'path';
import * as fs from 'fs';
import { execFile } from 'child_process';

export function activate(context: vscode.ExtensionContext) {
    const disposable = vscode.commands.registerCommand(
        'branch-iq.generateTests',
        async (uri?: vscode.Uri) => {
            try {
                // Get the Python file from the right-click context menu
                // or from the currently active editor.
                const targetUri =
                    uri ??
                    vscode.window.activeTextEditor?.document.uri;

                if (!targetUri) {
                    vscode.window.showErrorMessage(
                        'BranchIQ: Please open or select a Python file.'
                    );
                    return;
                }

                if (targetUri.fsPath.endsWith('.py') === false) {
                    vscode.window.showErrorMessage(
                        'BranchIQ: The selected file is not a Python file.'
                    );
                    return;
                }

                const sourceFile = targetUri.fsPath;

                // Find a Python interpreter.
                const python = await findPythonInterpreter();

                if (!python) {
                    vscode.window.showErrorMessage(
                        'BranchIQ: Python 3.10+ could not be found. ' +
                        'Install Python or select a Python interpreter in VS Code.'
                    );
                    return;
                }

                // The Python engine is bundled inside the extension.
                const enginePath = path.join(
                    context.extensionPath,
                    'engine',
                    'main.py'
                );

                if (!fs.existsSync(enginePath)) {
                    vscode.window.showErrorMessage(
                        `BranchIQ: Engine not found at ${enginePath}`
                    );
                    return;
                }

                await vscode.window.withProgress(
                    {
                        location: vscode.ProgressLocation.Notification,
                        title: 'BranchIQ: Generating tests...',
                        cancellable: false,
                    },
                    async () => {
                        await runEngine(
                            python,
                            enginePath,
                            sourceFile
                        );
                    }
                );
            } catch (error) {
                const message =
                    error instanceof Error
                        ? error.message
                        : String(error);

                vscode.window.showErrorMessage(
                    `BranchIQ: ${message}`
                );
            }
        }
    );

    context.subscriptions.push(disposable);
}

function findPythonInterpreter(): Promise<string | undefined> {
    return new Promise((resolve) => {
        const candidates =
            process.platform === 'win32'
                ? ['python', 'python3', 'py']
                : ['python3', 'python'];

        const checkNext = (index: number) => {
            if (index >= candidates.length) {
                resolve(undefined);
                return;
            }

            const candidate = candidates[index];

            execFile(
                candidate,
                ['--version'],
                { timeout: 5000 },
                (error, stdout, stderr) => {
                    if (!error) {
                        const version = `${stdout}${stderr}`.trim();

                        if (isPython310OrNewer(version)) {
                            resolve(candidate);
                            return;
                        }
                    }

                    checkNext(index + 1);
                }
            );
        };

        checkNext(0);
    });
}

function isPython310OrNewer(versionOutput: string): boolean {
    const match = versionOutput.match(
        /Python\s+(\d+)\.(\d+)(?:\.(\d+))?/
    );

    if (!match) {
        return false;
    }

    const major = Number(match[1]);
    const minor = Number(match[2]);

    if (major > 3) {
        return true;
    }

    return major === 3 && minor >= 10;
}

function runEngine(
    python: string,
    enginePath: string,
    sourceFile: string
): Promise<void> {
    return new Promise((resolve, reject) => {
        execFile(
            python,
            [enginePath, sourceFile],
            {
                cwd: path.dirname(sourceFile),
                maxBuffer: 10 * 1024 * 1024,
            },
            async (error, stdout, stderr) => {
                if (stdout) {
                    console.log(
                        `BranchIQ engine output:\n${stdout}`
                    );
                }

                if (stderr) {
                    console.error(
                        `BranchIQ engine error:\n${stderr}`
                    );
                }

                if (error) {
                    const exitCode = error.code;

                    let message = 'Test generation failed.';

                    if (exitCode === 1) {
                        message =
                            'Invalid Python file or command arguments.';
                    } else if (exitCode === 2) {
                        message =
                            'BranchIQ could not analyze the Python file. ' +
                            'Check the file for syntax errors.';
                    } else if (exitCode === 3) {
                        message =
                            'BranchIQ could not generate the test file. ' +
                            'The output file may already exist.';
                    }

                    reject(new Error(message));
                    return;
                }

                const testsDirectory = path.join(
                    path.dirname(sourceFile),
                    'tests'
                );

                const sourceName = path.basename(
                    sourceFile,
                    '.py'
                );

                const generatedTestPath = path.join(
                    testsDirectory,
                    `test_${sourceName}.py`
                );

                if (!fs.existsSync(generatedTestPath)) {
                    reject(
                        new Error(
                            'Test generation completed, but the generated test file could not be found.'
                        )
                    );
                    return;
                }

                const document =
                    await vscode.workspace.openTextDocument(
                        vscode.Uri.file(generatedTestPath)
                    );

                await vscode.window.showTextDocument(document);

                vscode.window.showInformationMessage(
                    `BranchIQ: Tests generated successfully — ${path.basename(
                        generatedTestPath
                    )}`
                );

                resolve();
            }
        );
    });
}

export function deactivate() {}