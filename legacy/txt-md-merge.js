const fs = require('fs');
const path = require('path');

// ==========================================
// 🛠️ 预设方案配置区 (可在此处修改设置)
// ==========================================
const CONFIG = {
    // ---------------- 路径配置 ----------------
    // 输入目录：默认为脚本所在目录。支持相对路径（相对于脚本）或绝对路径。
    inputDir: './', 
    
    // 输出目录：默认为脚本所在目录。支持相对路径（相对于脚本）或绝对路径。
    outputDir: './',
    
    // 输出文件名：默认为 "合并-【时间戳】.md"。
    // 使用 {timestamp} 占位符会自动替换为当前时间（如 20260911_153000）。
    outputFileName: '合并-{timestamp}.md',

    // ---------------- 排序配置 ----------------
    // 排序方式，可选值：
    // 'name'     - 按文件名称（支持中文拼音排序）
    // 'created'  - 按创建日期
    // 'modified' - 按修改日期
    // 'shot'     - 按拍摄日期（注：txt/md 无 EXIF 拍摄日期，此处自动降级使用“创建日期”代替）
    sortBy: 'created', 

    // ---------------- 格式配置 ----------------
    // 是否在各文件之间添加 Markdown 分隔符 (---)
    addSeparator: true,
    
    // 是否将原文件名（不含扩展名）作为每节的标题
    addTitle: true,
    
    // 标题的 Markdown 级别 (1-6)，例如 1 表示 # 文件名，2 表示 ## 文件名
    titleLevel: 2,

    // 是否包含隐藏文件（以 . 开头的文件）
    includeHidden: false,

    // 文件读取编码（通常为 utf-8）
    encoding: 'utf-8'
};

// ==========================================
// ⚙️ 核心逻辑区 (通常无需修改)
// ==========================================

/**
 * 解析配置中的路径，将相对路径转换为基于脚本所在目录的绝对路径
 */
function resolveConfigPath(targetPath) {
    if (path.isAbsolute(targetPath)) {
        return targetPath;
    }
    return path.resolve(__dirname, targetPath);
}

/**
 * 生成当前时间戳字符串 (格式: YYYYMMDD_HHmmss)
 */
function getTimestamp() {
    const now = new Date();
    const pad = n => n.toString().padStart(2, '0');
    return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
}

/**
 * 主执行函数
 */
function mergeFiles() {
    const inputPath = resolveConfigPath(CONFIG.inputDir);
    const outputPath = resolveConfigPath(CONFIG.outputDir);

    // 1. 校验输入目录
    if (!fs.existsSync(inputPath)) {
        console.error(`❌ 错误：输入目录不存在 -> ${inputPath}`);
        return;
    }

    // 2. 确保输出目录存在
    if (!fs.existsSync(outputPath)) {
        fs.mkdirSync(outputPath, { recursive: true });
    }

    // 3. 获取并过滤目标文件
    const allFiles = fs.readdirSync(inputPath);
    const targetFiles = allFiles.filter(file => {
        const ext = path.extname(file).toLowerCase();
        const isTargetExt = (ext === '.txt' || ext === '.md');
        const isHidden = file.startsWith('.');
        return isTargetExt && (CONFIG.includeHidden || !isHidden);
    });

    if (targetFiles.length === 0) {
        console.log('⚠️ 提示：在输入目录中未找到任何 .txt 或 .md 文件。');
        return;
    }

    // 4. 获取文件状态信息
    const fileInfos = targetFiles.map(file => {
        const filePath = path.join(inputPath, file);
        const stats = fs.statSync(filePath);
        return { name: file, path: filePath, stats };
    });

    // 5. 根据配置进行排序
    fileInfos.sort((a, b) => {
        switch (CONFIG.sortBy) {
            case 'name':
                // 使用 localeCompare 支持中文拼音自然排序
                return a.name.localeCompare(b.name, 'zh-CN'); 
            case 'created':
                return a.stats.birthtime.getTime() - b.stats.birthtime.getTime();
            case 'modified':
                return a.stats.mtime.getTime() - b.stats.mtime.getTime();
            case 'shot':
                // 文本文件没有传统意义上的“拍摄日期(EXIF)”，这里使用创建时间(birthtime)作为替代
                return a.stats.birthtime.getTime() - b.stats.birthtime.getTime(); 
            default:
                return 0;
        }
    });

    // 6. 拼接文件内容
    let content = '';
    const titlePrefix = CONFIG.addTitle ? '#'.repeat(CONFIG.titleLevel) + ' ' : '';

    fileInfos.forEach((info, index) => {
        // 添加标题
        if (CONFIG.addTitle) {
            const fileNameWithoutExt = path.parse(info.name).name;
            content += `${titlePrefix}${fileNameWithoutExt}\n\n`;
        }
        
        // 读取并添加文件内容
        const fileContent = fs.readFileSync(info.path, CONFIG.encoding);
        content += fileContent;
        
        // 确保内容以换行符结束，防止格式错乱
        if (!content.endsWith('\n')) {
            content += '\n';
        }
        
        // 添加分隔符或换行（最后一个文件后不添加）
        if (index < fileInfos.length - 1) {
            if (CONFIG.addSeparator) {
                content += '\n---\n\n';
            } else {
                content += '\n\n';
            }
        }
    });

    // 7. 生成最终输出文件名
    const timestamp = getTimestamp();
    let finalOutputName = CONFIG.outputFileName;
    if (finalOutputName.includes('{timestamp}')) {
        finalOutputName = finalOutputName.replace('{timestamp}', timestamp);
    }

    const finalOutputPath = path.join(outputPath, finalOutputName);
    
    // 8. 写入文件
    fs.writeFileSync(finalOutputPath, content, CONFIG.encoding);
    
    console.log('✅ 合并完成！');
    console.log(`📂 共处理 ${fileInfos.length} 个文件。`);
    console.log(`📄 输出路径：${finalOutputPath}`);
}

// 执行脚本
mergeFiles();