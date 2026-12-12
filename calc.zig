const std = @import("std");

pub fn main(init: std.process.Init) !void {
    const args = try init.minimal.args.toSlice(init.arena.allocator());
    if (args.len != 4 or args[2].len != 1) return usage();
    const a = std.fmt.parseFloat(f64, args[1]) catch return usage();
    const b = std.fmt.parseFloat(f64, args[3]) catch return usage();
    const result = switch (args[2][0]) {
        '+' => a + b,
        '-' => a - b,
        'x', '*' => a * b,
        '/' => if (b == 0) return error.DivisionByZero else a / b,
        else => return usage(),
    };
    var buf: [512]u8 = undefined;
    const line = try std.fmt.bufPrint(&buf, "{d}\n", .{result});
    try std.Io.File.stdout().writeStreamingAll(init.io, line);
}

fn usage() void {
    std.debug.print("usage: calc <a> <+ - x /> <b>\n", .{});
    std.process.exit(1);
}
